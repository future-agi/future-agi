"""summarize.py <results_dir> <N> (stdlib only; python3 -I). Needs BENCH_RUN in the environment.

Reads results/walks/r<i>-<cell>-<tree>/walk.json (measured walks only), results/states.txt, results/builds.txt and
results/STATUS; applies rule.txt (A1-A3); writes results/summary.json and results/summary.txt.
The verdict is computed and summary.json written BEFORE the report-only lines (FCP, observed LCP, LCP element
check, hero image / chunk request starts) are built; those are wrapped so they can never change the verdict.
Exit 0: the AUTH verdict is computed and not INVALID. Exit 1: INVALID. Exit 2: harness error.
"""
import json
import math
import os
import re
import sys

HERE = os.path.dirname(os.path.abspath(__file__))
CFG = json.load(open(os.path.join(HERE, "cells.json"), encoding="utf-8"))
TREE_STATE_KEY = {"BASE": "base", "AUTH": "auth"}
HERO = "img_observe_auth.svg"
AUTH_CELLS = ("auth-login-mobile", "auth-login-desktop", "auth-register-mobile", "auth-register-desktop")


def median(vals):
    s = sorted(v for v in vals if isinstance(v, (int, float)))
    if not s:
        return None
    m = len(s) // 2
    return s[m] if len(s) % 2 else (s[m - 1] + s[m]) / 2


def p75(vals):
    s = sorted(v for v in vals if isinstance(v, (int, float)))
    if not s:
        return None
    return s[max(0, math.ceil(0.75 * len(s)) - 1)]


def pct(base, head):
    if base in (None, 0) or head is None:
        return None
    return (base - head) / base * 100.0


def fmt(v, d=0):
    if v is None:
        return "-"
    if isinstance(v, bool):
        return str(v)
    return f"{v:.{d}f}" if isinstance(v, float) or d else str(v)


def main(argv):
    if len(argv) != 2:
        print(__doc__, file=sys.stderr)
        return 2
    res, n = argv[0], int(argv[1])
    bench_run = os.environ.get("BENCH_RUN", "")
    if not bench_run:
        print("BENCH_RUN unset", file=sys.stderr)
        return 2
    states = {}
    for line in open(os.path.join(res, "states.txt"), encoding="utf-8"):
        k, _, v = line.strip().partition(" ")
        if k:
            states[k] = v
    builds = {}
    for line in open(os.path.join(res, "builds.txt"), encoding="utf-8"):
        kv = dict(x.split("=", 1) for x in line.split() if "=" in x)
        if "tree" in kv:
            builds[kv["tree"]] = kv
    harness_errors = []
    for t in CFG["trees"]:
        if t not in builds:
            harness_errors.append(f"no build line for {t}")
        elif builds[t].get("sha") != states.get(TREE_STATE_KEY[t]):
            harness_errors.append(f"build {t} sha {builds[t].get('sha')} != states {states.get(TREE_STATE_KEY[t])}")
    if harness_errors:
        print("; ".join(harness_errors), file=sys.stderr)
        return 2

    wroot = os.path.join(res, "walks")
    groups = {}  # (cell, tree) -> list of walk dicts
    stray = []
    for d in sorted(os.listdir(wroot)):
        m = re.fullmatch(r"r(\d+)-(.+)-(BASE|AUTH)", d)
        if not m:
            continue
        rep, cell, tree = int(m.group(1)), m.group(2), m.group(3)
        p = os.path.join(wroot, d, "walk.json")
        w = json.load(open(p, encoding="utf-8")) if os.path.exists(p) else {"walk": d, "valid": False, "reasons": ["harness: walk.json missing"]}
        w["rep"] = rep
        w.setdefault("reasons", [])
        # Provenance: the walk ran against the tree's committed build.
        try:
            head = open(os.path.join(wroot, d, "tree.head"), encoding="utf-8").read().strip()
            idx = open(os.path.join(wroot, d, "index.sha256"), encoding="utf-8").read().strip()
        except OSError:
            head, idx = None, None
        if head != states.get(TREE_STATE_KEY[tree]) or idx != builds[tree].get("index_sha256"):
            w["valid"] = False
            w["reasons"].append(f"provenance: head {head} / index {idx} do not match states/builds for {tree}")
        if not (1 <= rep <= n):
            stray.append(d)
            continue
        groups.setdefault((cell, tree), []).append(w)

    cells = {c["id"]: c for c in CFG["cells"]}
    G = {}
    for cid, c in cells.items():
        for t in c["trees"]:
            ws = groups.get((cid, t), [])
            reps = sorted(w["rep"] for w in ws)
            dup = len(reps) != len(set(reps))
            valid = [w for w in ws if w.get("valid")]
            ok = (not dup) and len(ws) == n and len(valid) == n and sorted(w["rep"] for w in valid) == list(range(1, n + 1))
            g = {"cell": cid, "tree": t, "walks": len(ws), "valid": len(valid), "duplicate_reps": dup, "complete": ok,
                 "invalid_reasons": {f"r{w['rep']}": w.get("reasons") for w in ws if not w.get("valid")}}
            for k in ("lcp", "lcp_observed", "pw_lcp", "fcp", "fcp_observed", "pw_fcp", "tbt", "si", "js_bytes", "js_files",
                      "hero_img_start", "auth_chunk_start"):
                g[k] = median([w.get(k) for w in valid])
                g[k + "_reps"] = [w.get(k) for w in sorted(valid, key=lambda x: x["rep"])]
            g["cls_p75"] = p75([w.get("cls") for w in valid])
            g["cls_reps"] = [w.get("cls") for w in sorted(valid, key=lambda x: x["rep"])]
            g["lcp_elements"] = sorted({json.dumps(w.get("lcp_element"), sort_keys=True) for w in valid})
            g["third_party_hosts"] = sorted({h for w in valid for h in (w.get("third_party_hosts") or [])})
            g["lh_app_protocols"] = sorted({p for w in valid for p in (w.get("lh_app_protocols") or {})})
            g["lh_js_protocols"] = sorted({p for w in valid for p in (w.get("lh_js_protocols") or {})})
            g["js_after_window_files"] = sum(w.get("js_after_window_files") or 0 for w in valid)
            if c["kind"] == "trace":
                g["detail_count_reps"] = [w.get("detail_count") for w in valid]
                for k in ("detail_end", "trace_list_start", "trace_list_end", "voice_list_start", "voice_list_end",
                          "trace_text_first", "voice_text_first"):
                    g[k] = median([w.get(k) for w in valid])
                g["early_rows"] = sum(1 for w in valid if w.get("early_rows"))
                g["rows_ever"] = sum(1 for w in valid if w.get("rows_ever"))
                g["skills_offered_writes"] = sum(len(w.get("skills_offered_writes") or []) for w in valid)
                g["display_writes_literal"] = sum(len(w.get("display_writes") or []) for w in valid)
            G[(cid, t)] = g

    def complete(*keys):
        bad = [f"{k[0]}x{k[1]}" for k in keys if not G[k]["complete"]]
        return bad

    def auth_verdict(metric, inapp_metric):
        # metric: A1 (auth cells); inapp_metric: A3's LCP (inapp-first-d400 is a trace-kind cell).
        need = [(c, t) for c in ("auth-login-mobile", "auth-login-desktop", "auth-register-mobile", "auth-register-desktop",
                                 "inapp-first-d400") for t in ("BASE", "AUTH")]
        bad = complete(*need)
        if bad:
            return {"verdict": "INVALID", "why": f"cells without {n} valid reps: {bad}"}
        r = {}

        def ratio(cid):
            b, h = G[(cid, "BASE")][metric], G[(cid, "AUTH")][metric]
            return b, h
        a1 = {}
        for ff, other in (("mobile", "desktop"), ("desktop", "mobile")):
            imp = all((lambda bh: bh[0] is not None and bh[1] is not None and bh[1] <= 0.90 * bh[0])(ratio(f"auth-{pg}-{ff}")) for pg in ("login", "register"))
            nw = all((lambda bh: bh[0] is not None and bh[1] is not None and bh[1] <= 1.05 * bh[0])(ratio(f"auth-{pg}-{other}")) for pg in ("login", "register"))
            a1[ff] = {"improves_10pct_on_" + ff: imp, "not_worse_5pct_on_" + other: nw, "pass": imp and nw,
                      "detail": {f"auth-{pg}-{x}": {"base": ratio(f"auth-{pg}-{x}")[0], "head": ratio(f"auth-{pg}-{x}")[1],
                                                    "improve_pct": pct(*ratio(f"auth-{pg}-{x}"))}
                                 for pg in ("login", "register") for x in ("mobile", "desktop")}}
        r["A1"] = {"by_form_factor": a1, "pass": any(x["pass"] for x in a1.values())}
        a2 = {}
        for cid in ("auth-login-mobile", "auth-login-desktop", "auth-register-mobile", "auth-register-desktop"):
            b, h = G[(cid, "BASE")]["js_bytes"], G[(cid, "AUTH")]["js_bytes"]
            a2[cid] = {"base": b, "head": h, "pass": h is not None and b is not None and h <= 1.05 * b}
        r["A2"] = {"cells": a2, "pass": all(x["pass"] for x in a2.values())}
        b, h = G[("inapp-first-d400", "BASE")][inapp_metric], G[("inapp-first-d400", "AUTH")][inapp_metric]
        cb, ch = G[("inapp-first-d400", "BASE")]["cls_p75"], G[("inapp-first-d400", "AUTH")]["cls_p75"]
        lcp_ok = h is not None and b is not None and h <= 1.05 * b
        cls_ok = cb is not None and ch is not None and ch - cb <= 0.02
        r["A3"] = {"lcp_metric": inapp_metric, "lcp_base": b, "lcp_head": h, "improve_pct": pct(b, h),
                   "cls_p75_base": cb, "cls_p75_head": ch, "pass": lcp_ok and cls_ok}
        r["verdict"] = "SHIP" if all(r[k]["pass"] for k in ("A1", "A2", "A3")) else "DO NOT SHIP"
        return r

    # Verdict LCP (rule.txt "Metrics"): auth cells (A1) use the LH simulated LCP; the in-app cell (A3) uses the LH
    # observed LCP, which keeps the stub's detail/list delays.
    auth = auth_verdict("lcp", "lcp_observed")
    info = {"auth_on_simulated_lcp_everywhere": auth_verdict("lcp", "lcp").get("verdict"),
            "auth_on_lcp_observed_everywhere": auth_verdict("lcp_observed", "lcp_observed").get("verdict"),
            "auth_on_pw_lcp": auth_verdict("pw_lcp", "pw_lcp").get("verdict")}

    status_lines = []
    sp = os.path.join(res, "STATUS")
    if os.path.exists(sp):
        status_lines = [line.rstrip("\n") for line in open(sp, encoding="utf-8")]

    out = {"bench_run": bench_run, "n": n, "states": states, "builds": builds, "stray_walk_dirs": stray,
           "verdict_auth": auth, "informational": info,
           "cells": {f"{k[0]}|{k[1]}": v for k, v in G.items()}, "status": status_lines}
    with open(os.path.join(res, "summary.json"), "w", encoding="utf-8") as f:
        json.dump(out, f, indent=1, default=str)

    L = []
    L.append(f"fe1203 summary bench_run={bench_run} N={n}")
    L.append(" ".join(f"{k}={v}" for k, v in states.items()))
    L.append(f"VERDICT AUTH: {auth['verdict']}" + (f"  ({auth.get('why')})" if auth.get("why") else "") +
             "  [A1 on LH simulated LCP, A3 on LH observed LCP]")
    for k in sorted(x for x in auth if re.fullmatch(r"A\d", x)):
        L.append(f"  AUTH {k} pass={auth[k]['pass']} {json.dumps({kk: vv for kk, vv in auth[k].items() if kk != 'pass'}, default=str)[:900]}")
    L.append("FLAG informational verdicts (never change the verdict): " + " ".join(f"{k}={v}" for k, v in info.items()))
    L.append("")
    hdr = f"{'cell':24} {'tree':5} {'ok':>3} {'LCP':>7} {'LCPobs':>7} {'pwLCP':>7} {'FCP':>6} {'TBT':>6} {'CLSp75':>7} {'JSkB':>7} {'JSn':>4}"
    L.append(hdr)
    for (cid, t), g in G.items():
        L.append(f"{cid:24} {t:5} {g['valid']:>3} {fmt(g['lcp']):>7} {fmt(g['lcp_observed']):>7} {fmt(g['pw_lcp']):>7} "
                 f"{fmt(g['fcp']):>6} {fmt(g['tbt']):>6} {fmt(g['cls_p75'], 3):>7} "
                 f"{fmt(None if g['js_bytes'] is None else g['js_bytes'] / 1024, 1):>7} {fmt(g['js_files']):>4}")
    L.append("")
    L.append("in-app cell timeline medians (ms from navigation start, PW pass):")
    for (cid, t), g in G.items():
        if cells[cid]["kind"] != "trace":
            continue
        L.append(f"  {cid:20} {t:5} detailGETs={g.get('detail_count_reps')} detailEnd={fmt(g.get('detail_end'))} "
                 f"traceList={fmt(g.get('trace_list_start'))}->{fmt(g.get('trace_list_end'))} "
                 f"traceRows={fmt(g.get('trace_text_first'))} rowsEver={g.get('rows_ever')}")
    L.append("")

    # ---- report-only lines (rule.txt "Report-only"): never change a verdict; any failure here is one line.
    try:
        L.append("REPORT FCP per auth cell, median ms over valid reps (LH simulated / LH observed / PW pass):")
        for cid in AUTH_CELLS:
            for t in ("BASE", "AUTH"):
                g = G[(cid, t)]
                L.append(f"  {cid:24} {t:5} {fmt(g['fcp'])} / {fmt(g['fcp_observed'])} / {fmt(g['pw_fcp'])}")
        L.append("REPORT observed LCP per auth cell, median ms over valid reps (LH observed / PW pass; LH simulated is the A1 metric):")
        for cid in AUTH_CELLS:
            for t in ("BASE", "AUTH"):
                g = G[(cid, t)]
                L.append(f"  {cid:24} {t:5} {fmt(g['lcp_observed'])} / {fmt(g['pw_lcp'])}   (simulated {fmt(g['lcp'])})")
        L.append("REPORT LCP element per auth cell (LH pass, every valid rep must be the hero <img> " + HERO + "):")
        hero_bad = []
        for cid in AUTH_CELLS:
            for t in ("BASE", "AUTH"):
                vw = [w for w in groups.get((cid, t), []) if w.get("valid")]
                bad = []
                for w in vw:
                    snip = ((w.get("lcp_element") or {}).get("snippet") or "")
                    if not (snip.lstrip().startswith("<img") and HERO in snip):
                        bad.append(f"r{w['rep']}:{json.dumps(w.get('lcp_element'), sort_keys=True)[:200]}")
                L.append(f"  {cid:24} {t:5} hero_img_reps={len(vw) - len(bad)}/{len(vw)}")
                if bad:
                    hero_bad.append(f"{cid}x{t} {bad}")
        L.append("FLAG LCP element is not the hero img: " + ("; ".join(hero_bad) if hero_bad else "none (all valid reps of all 8 auth groups are the hero img)"))
        L.append("REPORT request start of " + HERO + " and of the cell's own login/register chunk, ms from navigation start "
                 "(PW pass, Playwright request event), median over valid reps (n = reps with a value):")
        chunk_missing = []
        for cid in AUTH_CELLS:
            for t in ("BASE", "AUTH"):
                vw = [w for w in groups.get((cid, t), []) if w.get("valid")]
                hs = [w.get("hero_img_start") for w in vw if isinstance(w.get("hero_img_start"), (int, float))]
                cs = [w.get("auth_chunk_start") for w in vw if isinstance(w.get("auth_chunk_start"), (int, float))]
                names = sorted({w.get("auth_chunk_path") for w in vw if w.get("auth_chunk_path")})
                L.append(f"  {cid:24} {t:5} hero_img={fmt(median(hs))} (n={len(hs)}) chunk={fmt(median(cs))} (n={len(cs)}) {names}")
                if len(cs) < len(vw) or len(hs) < len(vw):
                    chunk_missing.append(f"{cid}x{t} hero {len(hs)}/{len(vw)} chunk {len(cs)}/{len(vw)}")
        L.append("FLAG request-start values missing (hero image or login/register chunk not requested under the expected name; "
                 "see js_request_starts in the walk.json files): " + ("; ".join(chunk_missing) if chunk_missing else "none"))
    except Exception as e:  # noqa: BLE001 - report-only
        L.append(f"FLAG report-only section failed: {e!r}")
    L.append("")
    L.append("FLAG LCP elements per cell x tree (different elements => % not like-for-like):")
    for (cid, t), g in G.items():
        L.append(f"  {cid:24} {t:5} {g['lcp_elements'][:3]}")
    L.append("FLAG third-party hosts per cell x tree: " + "; ".join(f"{k[0]}x{k[1]}={g['third_party_hosts']}" for k, g in G.items() if g["third_party_hosts"]))
    L.append("FLAG protocol to the tree origin in the LH pass (declared limitation: cleartext HTTP/1.1, production is "
             "TLS, normally h2): " + "; ".join(f"{k[0]}x{k[1]}=all{g['lh_app_protocols']}/js{g['lh_js_protocols']}" for k, g in G.items()))
    L.append("FLAG .js lines after the PW window end (+250 ms grace; not counted in JS bytes), summed over valid reps: " +
             ("; ".join(f"{k[0]}x{k[1]}={g['js_after_window_files']}" for k, g in G.items() if g["js_after_window_files"]) or "none"))
    inval = {f"{k[0]}x{k[1]}": g["invalid_reasons"] for k, g in G.items() if g["invalid_reasons"] or not g["complete"]}
    L.append("invalid / incomplete groups: " + (json.dumps(inval, default=str)[:4000] if inval else "none"))
    if stray:
        L.append(f"stray walk dirs (rep outside 1..{n}): {stray}")
    L.append("")
    L.append("step timings (results/STATUS):")
    L.extend("  " + s for s in status_lines)
    txt = "\n".join(L) + "\n"
    with open(os.path.join(res, "summary.txt"), "w", encoding="utf-8") as f:
        f.write(txt)
    print(txt)
    return 1 if auth["verdict"] == "INVALID" else 0


if __name__ == "__main__":
    try:
        sys.exit(main(sys.argv[1:]))
    except Exception as e:  # noqa: BLE001 - a crash is a harness error, exit 2
        print(f"summarize crashed: {e!r}", file=sys.stderr)
        sys.exit(2)
