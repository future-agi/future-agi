"""TH-10979 users remap bench summarizer, PR #5363 base vs head (VM only; plain Python, stdlib only, no ClickHouse).

Reads results/walk-*.json of this BENCH_RUN, applies the pre-declared rule in results/RULE.txt and writes
results/summary.json and results/summary.txt. It issues no SQL. The pre-seed dry-run records
results/dry-<mode>-<cluster>-<arm>.json do not match the walk-*.json glob; any walk-*.json marked "dry_run" is
INVALID.

Outcomes, in this order (the first that applies is the VERDICT; INVALID and FAIL-EQUALITY exit 1, PASS and FAIL
exit 0 because a verdict is a result):
  INVALID        a (mode, arm, cluster, fixture) with fewer than N valid walks of this bench_run, a missing /
                 duplicate / extra walk, a walk whose git sha is not the states.txt sha of its arm, a u_us_mp walk
                 with < 20 remap parts, a response hash that differs between the cold and the warm request of one
                 walk (not reproducible), a statement count per request that is not one value per fixture,
                 N odd, BENCH_RUN unset. Equality findings are still printed.
  FAIL-EQUALITY  for some (mode, cluster, fixture, phase, rep) the head response hash differs from the base one,
                 or some walk has row_ids_match_expected false. Printed even when the run is also INVALID.
  PASS / FAIL    PASS needs P1..P6 (rule.txt); FAIL prints every failing clause. P5 is the HARD GATE.
Report only (never gated): per-statement read_rows / marks / CPU, EXPLAIN C1 p50 per ref (FLAG when head > base +
100 ms), C1 spans read_rows per ref, instant-eval timings.

Usage: python summarize.py <results_dir> <n>
       python summarize.py --selftest      (synthetic walks through the same code; prints SELFTEST_OK)
"""

import glob
import json
import os
import re
import statistics
import sys

CLUSTERS = ("u_empty", "u_us", "u_us_mp")
FIXTURES = ("S", "L")
ARMS = ("base", "head")
PHASES = ("cold", "warm")
CLASSES = ("C1", "C2", "C3")
CLASS_METRICS = (
    "duration_us", "query_duration_ms", "read_rows", "read_bytes", "memory_usage", "pe_selected_parts",
    "pe_selected_marks", "pe_selected_rows", "pe_cpu_virtual_us",
)
MP_MIN_PARTS = 20
SHA_RE = re.compile(r"[0-9a-f]{40}")
# Pre-declared thresholds (rule.txt).
P1_H4_MS = 150.0
P2_FRACTION = 0.25
P3_WALL_MS = 1100.0
P4_C1_MEMORY_BYTES = 50_000_000
P5_FACTOR = 1.05
P6_FRACTION = 0.25
EXPLAIN_FLAG_MS = 100.0


def med(values):
    values = [v for v in values if v is not None]
    return statistics.median(values) if values else None


def rnd(value, digits=1):
    return None if value is None else round(value, digits)


def sub(a, b):
    return None if a is None or b is None else a - b


def fmt(value):
    if value is None:
        return "None"
    if isinstance(value, float):
        return f"{value:.1f}"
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


def request_metrics(req):
    out = {
        "wall_ms": req.get("wall_ms"),
        "sum_c123_ms": (req.get("sum_c123_us") or 0) / 1000,
        "server_app_ms": (req.get("server_app_us") or 0) / 1000,
        "app_statement_count": req.get("app_statement_count"),
    }
    by_class = req.get("by_class") or {}
    for cls in CLASSES:
        entry = by_class.get(cls) or {}
        for m in CLASS_METRICS:
            out[f"{cls}.{m}"] = entry.get(m)
        out[f"{cls}.ms"] = None if entry.get("duration_us") is None else entry["duration_us"] / 1000
    return out


def expected_keys(n):
    keys = {("b1", arm, c, fx, f"r{i}") for arm in ARMS for c in CLUSTERS for fx in FIXTURES for i in range(1, n + 1)}
    keys |= {("ie", arm, "u_us", "S", f"r{i}") for arm in ARMS for i in range(1, n + 1)}
    return keys


def cells():
    out = [("b1", fx, c) for fx in FIXTURES for c in CLUSTERS]
    out.append(("ie", "S", "u_us"))
    return out


def explain_runs_ms(walk):
    runs = (((walk.get("explain") or {}).get("C1") or {}).get("explain")) or []
    return [r["server_duration_us"] / 1000 for r in runs if r.get("server_duration_us") is not None]


def spans_probe_of(walk):
    if walk.get("mode") == "ie":
        return walk.get("spans_probe") or {}
    return (((walk.get("explain") or {}).get("C1") or {}).get("spans_probe")) or {}


def evaluate(walks, states, n, run, rule_text):
    """walks: {(mode, arm, cluster, fixture, rep): walk dict}. Returns a result dict with verdict, rc, lines."""

    problems = []
    if n < 2 or n % 2:
        problems.append(f"n={n}: the ref and cluster order is balanced only for an even N >= 2")
    for arm in ARMS:
        sha = states.get(arm)
        if not (isinstance(sha, str) and SHA_RE.fullmatch(sha)):
            problems.append(f"states.txt {arm} line {sha!r} is not 40 lowercase hex")
    want = expected_keys(n)
    missing = sorted(want - set(walks))
    extra = sorted(set(walks) - want)
    if missing:
        problems.append(f"missing walks {missing}")
    if extra:
        problems.append(f"unexpected walks {extra}")
    for key, w in sorted(walks.items()):
        mode, arm, cluster, fx, rep = key
        if not w.get("valid"):
            problems.append(f"walk {key} invalid: {w.get('invalid')}")
        sha = w.get("git_sha")
        if not (isinstance(sha, str) and SHA_RE.fullmatch(sha)):
            problems.append(f"walk {key} git_sha {sha!r} is not 40 lowercase hex")
        elif sha != states.get(arm):
            problems.append(f"walk {key} git_sha {sha} != states.txt {arm} {states.get(arm)} (wrong ref)")
        phases = [r.get("phase") for r in w.get("requests") or []]
        if phases != list(PHASES):
            problems.append(f"walk {key} requests {phases}, expected {list(PHASES)}")
        if cluster == "u_us_mp":
            for when in ("parts_before", "parts_after"):
                for table in ("end_user_id_remap", "trace_session_id_remap"):
                    parts = ((w.get(when) or {}).get(table) or {}).get("parts")
                    if parts is None or parts < MP_MIN_PARTS:
                        problems.append(f"walk {key} {when} u_us_mp {table} parts {parts} < {MP_MIN_PARTS}")
        reqs = {r.get("phase"): r for r in w.get("requests") or []}
        cold, warm = reqs.get("cold"), reqs.get("warm")
        if cold and warm and cold.get("response_sha256_notoken") != warm.get("response_sha256_notoken"):
            problems.append(f"walk {key} response hash differs between the cold and the warm request (not reproducible)")

    # One statement count per request and fixture, across every b1 cluster and arm.
    statement_counts = {}
    for fx in FIXTURES:
        seen = set()
        for (mode, arm, cluster, f, _rep), w in walks.items():
            if mode == "b1" and f == fx:
                for r in w.get("requests") or []:
                    if r.get("app_statement_count") is not None:
                        seen.add(r["app_statement_count"])
        statement_counts[fx] = sorted(seen)
        if len(seen) != 1:
            problems.append(f"fixture {fx}: app statement counts per request {sorted(seen)} are not one value")

    # Response equality (head vs base). The full hash includes the cursor token; if the token itself is not
    # reproducible within one ref (cold vs warm of the same walk differ while the token-free hashes agree), the
    # token-free hash is used for every comparison, and the report says so.
    token_unstable = False
    for w in walks.values():
        reqs = {r.get("phase"): r for r in w.get("requests") or []}
        cold, warm = reqs.get("cold"), reqs.get("warm")
        if cold and warm and cold.get("response_sha256") != warm.get("response_sha256"):
            token_unstable = True
    hash_field = "response_sha256_notoken" if token_unstable else "response_sha256"
    equality = []
    for (mode, arm, cluster, fx, rep), w in sorted(walks.items()):
        if arm != "base":
            continue
        h = walks.get((mode, "head", cluster, fx, rep))
        if h is None:
            continue
        breq = {r.get("phase"): r for r in w.get("requests") or []}
        hreq = {r.get("phase"): r for r in h.get("requests") or []}
        for phase in PHASES:
            b, hh = breq.get(phase), hreq.get(phase)
            if b is None or hh is None:
                continue
            if b.get(hash_field) != hh.get(hash_field):
                equality.append(f"{mode} {cluster} {fx} {rep} {phase}: head {hash_field} {str(hh.get(hash_field))[:16]} != base {str(b.get(hash_field))[:16]}")
    for key, w in sorted(walks.items()):
        for r in w.get("requests") or []:
            if r.get("row_ids_match_expected") is False:
                equality.append(f"{key} {r.get('phase')}: row_ids_match_expected is false")

    # Table: (mode, fixture, phase, cluster, arm) -> metric -> per_rep / p50.
    table = {}
    for mode, fx, c in cells():
        for arm in ARMS:
            for phase in PHASES:
                per = {}
                for i in range(1, n + 1):
                    w = walks.get((mode, arm, c, fx, f"r{i}"))
                    req = next((r for r in (w or {}).get("requests") or [] if r.get("phase") == phase), None)
                    for m, v in (request_metrics(req) if req else {}).items():
                        per.setdefault(m, []).append(v)
                table[(mode, fx, phase, c, arm)] = {m: {"per_rep": v, "p50": med(v)} for m, v in per.items()}

    def p50(mode, fx, phase, c, arm, m):
        return (table.get((mode, fx, phase, c, arm), {}).get(m) or {}).get("p50")

    def h4(fx, phase, c, arm):
        return sub(p50("b1", fx, phase, c, arm, "sum_c123_ms"), p50("b1", fx, phase, "u_empty", arm, "sum_c123_ms"))

    rules = []

    def add(rid, ok, text):
        rules.append({"id": rid, "ok": bool(ok), "text": f"{rid} {'ok' if ok else 'FAIL'}: {text}"})

    v = h4("S", "cold", "u_us", "head")
    add("P1", v is not None and v <= P1_H4_MS, f"S cold u_us head H4 share {fmt(v)} ms <= {P1_H4_MS:.0f} ms (base {fmt(h4('S', 'cold', 'u_us', 'base'))})")
    hv, bv = h4("S", "cold", "u_us_mp", "head"), h4("S", "cold", "u_us_mp", "base")
    add("P2", hv is not None and bv is not None and bv > 0 and hv <= P2_FRACTION * bv,
        f"S cold u_us_mp head H4 {fmt(hv)} ms <= {P2_FRACTION:.0%} of base H4 {fmt(bv)} ms")
    v = p50("b1", "S", "cold", "u_us", "head", "wall_ms")
    add("P3", v is not None and v <= P3_WALL_MS, f"S cold u_us head wall p50 {fmt(v)} ms <= {P3_WALL_MS:.0f} ms")
    mem = {c: p50("b1", "S", "cold", c, "head", "C1.memory_usage") for c in ("u_us", "u_us_mp")}
    add("P4", all(m is not None and m <= P4_C1_MEMORY_BYTES for m in mem.values()),
        f"head C1 memory p50 S cold {mem} bytes <= {P4_C1_MEMORY_BYTES} (50 MB = 10^6 bytes)")
    for fx in FIXTURES:
        for phase in PHASES:
            hw = p50("b1", fx, phase, "u_empty", "head", "wall_ms")
            bw = p50("b1", fx, phase, "u_empty", "base", "wall_ms")
            add(f"P5 {fx} {phase}", hw is not None and bw is not None and bw > 0 and hw <= P5_FACTOR * bw,
                f"HARD GATE {fx} {phase} head u_empty wall p50 {fmt(hw)} ms <= {P5_FACTOR} x base {fmt(bw)} ms")
    hv, bv = h4("L", "cold", "u_us", "head"), h4("L", "cold", "u_us", "base")
    add("P6", hv is not None and bv is not None and bv > 0 and hv <= P6_FRACTION * bv,
        f"L cold u_us head H4 {fmt(hv)} ms <= {P6_FRACTION:.0%} of base H4 {fmt(bv)} ms")

    # Report only: EXPLAIN C1 p50 per ref (pooled over the reps' EXPLAIN runs), C1 spans read_rows per ref.
    explain = {}
    spans = {}
    for mode, fx, c in cells():
        if mode != "b1":
            continue
        for arm in ARMS:
            pooled, sp_out, sp_read = [], [], []
            avail = 0
            for i in range(1, n + 1):
                w = walks.get((mode, arm, c, fx, f"r{i}")) or {}
                pooled.extend(explain_runs_ms(w))
                sp = spans_probe_of(w)
                if sp.get("available"):
                    avail += 1
                    sp_out.append(sp.get("spans_out_rows"))
                    sp_read.append(sp.get("statement_read_rows"))
            explain[(fx, c, arm)] = med(pooled)
            spans[(fx, c, arm)] = {"available_walks": avail, "spans_out_rows_p50": med(sp_out), "statement_read_rows_p50": med(sp_read)}
    explain_flags = []
    for fx in FIXTURES:
        for c in CLUSTERS:
            b, h = explain.get((fx, c, "base")), explain.get((fx, c, "head"))
            if b is not None and h is not None and h > b + EXPLAIN_FLAG_MS:
                explain_flags.append(f"{fx} {c}: EXPLAIN C1 p50 head {fmt(h)} ms > base {fmt(b)} ms + {EXPLAIN_FLAG_MS:.0f}")
    overall = {}
    for arm in ARMS:
        pooled = []
        for (mode, a, c, fx, rep), w in walks.items():
            if mode == "b1" and a == arm:
                pooled.extend(explain_runs_ms(w))
        overall[arm] = med(pooled)
    if overall["base"] is not None and overall["head"] is not None and overall["head"] > overall["base"] + EXPLAIN_FLAG_MS:
        explain_flags.append(f"all cells: EXPLAIN C1 p50 head {fmt(overall['head'])} ms > base {fmt(overall['base'])} ms + {EXPLAIN_FLAG_MS:.0f}")

    lines = [f"bench_run {run} n={n} base={states.get('base')} head={states.get('head')} walks={len(walks)} hash={hash_field}"]
    if token_unstable:
        lines.append("NOTE the cursor token differs between the cold and warm response of one ref: equality uses the token-free hash")
    for mode, fx, c in cells():
        for phase in PHASES:
            for arm in ARMS:
                t = table[(mode, fx, phase, c, arm)]

                def g(m, digits=1, _t=t):
                    return rnd((_t.get(m) or {}).get("p50"), digits)

                cls_parts = " ".join(
                    f"{cls} ms {g(cls + '.ms', 2)} rr {g(cls + '.read_rows', 0)} parts {g(cls + '.pe_selected_parts', 0)}"
                    f" marks {g(cls + '.pe_selected_marks', 0)} cpu_ms {rnd(None if g(cls + '.pe_cpu_virtual_us', 0) is None else g(cls + '.pe_cpu_virtual_us', 0) / 1000, 1)}"
                    f" mem {g(cls + '.memory_usage', 0)};"
                    for cls in CLASSES
                )
                lines.append(
                    f"{mode} {fx} {phase} {c:<8} {arm:<4} wall p50 {g('wall_ms')} {[rnd(x) for x in (t.get('wall_ms') or {}).get('per_rep', [])]} "
                    f"| sum C123 p50 {g('sum_c123_ms', 2)} | app stmts ms {g('server_app_ms', 2)} | {cls_parts}"
                )
            if mode == "b1":
                lines.append(
                    f"b1 {fx} {phase} {c:<8} H4 share ms base {fmt(h4(fx, phase, c, 'base'))} head {fmt(h4(fx, phase, c, 'head'))}"
                )
    for (fx, c, arm), ms in sorted(explain.items()):
        sp = spans[(fx, c, arm)]
        lines.append(
            f"report {fx} {c} {arm}: EXPLAIN C1 p50 {fmt(ms)} ms; C1 spans-step out rows p50 {fmt(sp['spans_out_rows_p50'])} "
            f"(probe replay read_rows p50 {fmt(sp['statement_read_rows_p50'])}, probe walks {sp['available_walks']}/{n})"
        )
    lines.append(f"report EXPLAIN C1 p50 all cells base {fmt(overall['base'])} ms head {fmt(overall['head'])} ms")
    lines += [f"FLAG {f}" for f in explain_flags]
    ie_sp = {}
    for arm in ARMS:
        outs = [spans_probe_of(walks.get(("ie", arm, "u_us", "S", f"r{i}")) or {}) for i in range(1, n + 1)]
        ie_sp[arm] = med([s.get("spans_out_rows") for s in outs if s.get("available")])
    lines.append(f"report instant-eval spans-step out rows p50 base {fmt(ie_sp['base'])} head {fmt(ie_sp['head'])}")
    lines.append(f"statement counts per request {json.dumps(statement_counts)}")
    lines += [r["text"] for r in rules]
    lines += [f"EQUALITY {e}" for e in equality]
    if problems:
        lines += [f"INVALID {p}" for p in problems]
        verdict, rc = "INVALID", 1
    elif equality:
        verdict, rc = "FAIL-EQUALITY", 1
    elif all(r["ok"] for r in rules):
        verdict, rc = "PASS", 0
    else:
        verdict, rc = "FAIL", 0
    lines.append(f"VERDICT {verdict}" + ("" if rc == 0 else " (nothing is read from this run beyond the diagnosis above)"))
    summary = {
        "bench_run": run, "n": n, "states": states, "hash_field": hash_field, "token_unstable": token_unstable,
        "verdict": verdict, "problems": problems, "equality": equality, "rules": rules,
        "table": {"/".join(k): v for k, v in table.items()},
        "h4_share_ms": {f"{fx}/{ph}/{c}/{arm}": h4(fx, ph, c, arm) for fx in FIXTURES for ph in PHASES for c in CLUSTERS for arm in ARMS},
        "explain_c1_p50_ms": {"/".join(k): v for k, v in explain.items()},
        "explain_flags": explain_flags,
        "spans_probe": {"/".join(k): v for k, v in spans.items()},
        "statement_counts": statement_counts,
        "rule": rule_text,
    }
    return {"verdict": verdict, "rc": rc, "lines": lines, "summary": summary}


def main(results, n):
    run = os.environ.get("BENCH_RUN")
    if not run:
        print("INVALID BENCH_RUN is unset or empty; run_all.sh must pass it (no walk is read without it)")
        return 1
    walks, foreign = {}, []
    for path in sorted(glob.glob(os.path.join(results, "walk-*.json"))):
        with open(path) as fh:
            w = json.load(fh)
        if w.get("dry_run"):
            print(f"INVALID {os.path.basename(path)} is a dry-run record under a walk name")
            return 1
        if w.get("bench_run") != run:
            foreign.append(os.path.basename(path))
            continue
        key = (w.get("mode"), w.get("arm"), w.get("cluster"), w.get("fixture"), w.get("rep"))
        if key in walks:
            print(f"INVALID duplicate walk {key}")
            return 1
        walks[key] = w
    with open(os.path.join(results, "RULE.txt")) as fh:
        rule = fh.read()
    res = evaluate(walks, read_states(results), n, run, rule)
    res["summary"]["foreign_files"] = foreign
    with open(os.path.join(results, "summary.json"), "w") as fh:
        json.dump(res["summary"], fh, indent=1, default=str)
    with open(os.path.join(results, "summary.txt"), "w") as fh:
        fh.write("\n".join(res["lines"]) + "\n")
    print("\n".join(res["lines"]))
    return res["rc"]


# ---------------------------------------------------------------- selftest (synthetic walks, same code path)

SYN_SHA = {"base": "4" * 40, "head": "c" * 40, "scratch": "5" * 40}


def _syn_walk(mode, arm, cluster, fx, rep, scenario):
    # sum C123 above the floor: base H4 large, head H4 small (the PASS shape).
    floor = {("S", "cold"): 800.0, ("L", "cold"): 2400.0, ("S", "warm"): 400.0, ("L", "warm"): 1500.0}
    base_extra = {"u_empty": 0.0, "u_us": 1200.0, "u_us_mp": 1500.0}
    head_extra = {"u_empty": 0.0, "u_us": 100.0, "u_us_mp": 300.0}
    if fx == "L":
        base_extra = {"u_empty": 0.0, "u_us": 1100.0, "u_us_mp": 1400.0}
        head_extra = {"u_empty": 0.0, "u_us": 200.0, "u_us_mp": 300.0}
    reqs = []
    for phase in PHASES:
        base_ms = floor[(fx, phase)]
        ms = base_ms + (base_extra if arm == "base" else head_extra)[cluster]
        if arm == "head" and cluster == "u_empty":
            ms = base_ms * (1.2 if scenario == "p5_fail" else 1.01)
        # One digest per (mode, cluster, fixture, rep): cold and warm of a walk agree, both arms agree.
        digest = f"{mode}-{cluster}-{fx}-{rep}"
        if arm == "head" and scenario == "equality" and (mode, cluster, fx, rep) == ("b1", "u_us", "S", "r1"):
            digest += "-changed"
        memory = 433_000_000 if arm == "base" else 20_000_000
        reqs.append({
            "phase": phase, "status": 200, "wall_ms": ms + 100.0, "sum_c123_us": int(ms * 1000),
            "server_app_us": int(ms * 1000), "app_statement_count": 3 if mode == "b1" else 1,
            "by_class": {
                "C1": {"duration_us": int(ms * 1000), "read_rows": 1000, "memory_usage": memory},
                "C2": {"duration_us": 0}, "C3": {"duration_us": 0},
            },
            "response_sha256": "h-" + digest, "response_sha256_notoken": "n-" + digest,
            "row_ids_match_expected": True if mode == "b1" else None,
        })
    parts = {"end_user_id_remap": {"parts": 20 if cluster == "u_us_mp" else 1}, "trace_session_id_remap": {"parts": 20 if cluster == "u_us_mp" else 1}}
    probe = {"available": True, "spans_out_rows": 200_000 if arm == "head" else 0, "statement_read_rows": 1_000_000}
    walk = {
        "bench_run": "selftest", "arm": arm, "mode": mode, "cluster": cluster, "fixture": fx, "rep": rep,
        "valid": True, "invalid": [], "git_sha": SYN_SHA[arm], "requests": reqs, "parts_before": parts, "parts_after": parts,
    }
    if mode == "ie":
        walk["spans_probe"] = probe
    else:
        walk["explain"] = {"C1": {"explain": [{"server_duration_us": (600_000 if arm == "base" else 650_000)}] * 3, "spans_probe": probe}}
    return walk


def _syn_walks(n, scenario):
    walks = {}
    for key in expected_keys(n):
        mode, arm, cluster, fx, rep = key
        walks[key] = _syn_walk(mode, arm, cluster, fx, rep, scenario)
    if scenario == "missing":
        walks.pop(("b1", "head", "u_us_mp", "L", "r3"))
    return walks


def selftest():
    n = 6
    states = dict(SYN_SHA)
    expect = {"pass": "PASS", "p5_fail": "FAIL", "equality": "FAIL-EQUALITY", "missing": "INVALID"}
    for scenario, verdict in expect.items():
        res = evaluate(_syn_walks(n, scenario), states, n, "selftest", "selftest rule")
        text = "\n".join(res["lines"])
        assert res["verdict"] == verdict, (scenario, res["verdict"], text)
        if scenario == "p5_fail":
            assert "P5 S cold FAIL" in text and "P5 L warm FAIL" in text and "P1 ok" in text, text
        if scenario == "pass":
            assert all(r["ok"] for r in res["summary"]["rules"]), text
            assert res["summary"]["explain_flags"] == [], text
        print("selftest", scenario, res["verdict"], flush=True)
    # A wrong ref and a u_us_mp part count below 20 are INVALID.
    walks = _syn_walks(n, "pass")
    walks[("b1", "head", "u_us", "S", "r1")]["git_sha"] = "d" * 40
    walks[("b1", "head", "u_us_mp", "S", "r2")]["parts_after"] = {"end_user_id_remap": {"parts": 19}, "trace_session_id_remap": {"parts": 20}}
    res = evaluate(walks, states, n, "selftest", "selftest rule")
    assert res["verdict"] == "INVALID" and "wrong ref" in "\n".join(res["lines"]) and "parts 19" in "\n".join(res["lines"]), res["lines"]
    print("selftest wrong_ref_and_parts INVALID", flush=True)
    print("SELFTEST_OK")
    return 0


if __name__ == "__main__":
    if len(sys.argv) == 2 and sys.argv[1] == "--selftest":
        sys.exit(selftest())
    sys.exit(main(sys.argv[1], int(sys.argv[2])))
