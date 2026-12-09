#!/usr/bin/env python3
"""Merge the previous run's archives with this VM's new jobs and compute verdicts,
the internal/server union, and the BASE->tip differential. Case ids only."""
import gzip, json, sys, os, hashlib, collections, re
R4 = "/srv/fleet/work/wt-r4/proof/ome32-r4"
NEW = "/srv/fleet/work/proof"
OUT = sys.argv[1] if len(sys.argv) > 1 else "/srv/fleet/work/proof/out"
os.makedirs(OUT, exist_ok=True)
man = json.load(open(f"{R4}/manifest.json"))
SERVER = "github.com/futureagi/agentcc-gateway/internal/server"
# jobs from the previous run that this run replaces (no terminal there)
REPLACE = {"base": {"heavy:server-spendguard-cat2false", "heavy:server-spendguard-cat2true"},
           "tip": {"heavy:server-spendguard-cat2false", "heavy:server-spendguard-cat2true", "lane-state"}}
NEWJOBS = ["lane-state", "heavy-spendguard-cat2false", "heavy-spendguard-cat2true"] + [
    f"server-cat2-{s}-{p}" for s in ("request", "org", "node") for p in ("ontrue", "onfalse", "rest")]

def lines_of_prev(tree):
    with gzip.open(f"{R4}/{'base' if tree=='base' else 'head'}.json.gz", "rt") as f:
        return f.read().splitlines()

def stats(lines):
    started, term = set(), {}
    counts = collections.Counter()
    for l in lines:
        try: e = json.loads(l)
        except Exception: continue
        a, t = e.get("Action"), e.get("Test")
        if not t: continue
        k = (e.get("Package"), t)
        if a == "run": started.add(k)
        elif a in ("pass", "fail", "skip"):
            counts[a] += 1
            prev = term.get(k)
            term[k] = "fail" if "fail" in (prev, a) else (a if prev in (None, "skip") else prev)
    return started, term, counts

result = {}
for tree in ("base", "tip"):
    prev = lines_of_prev(tree)
    jobs_out, superseded, merged = [], [], []
    for j in man[tree]["jobs"]:
        seg = prev[int(j["first_line"]) - 1:int(j["last_line"])]
        if j["job"] in REPLACE[tree]:
            superseded.append((j, seg)); continue
        merged.extend(seg)
        jobs_out.append(dict(j, origin="previous run (VM o32-r4w-427e)", first_line=len(merged)-len(seg)+1, last_line=len(merged)))
    for name in NEWJOBS:
        p = f"{NEW}/{tree}/{name}.json"
        if not os.path.exists(p): continue
        meta = json.load(open(f"{NEW}/{tree}/{name}.meta")) if os.path.exists(f"{NEW}/{tree}/{name}.meta") else {"exit": None}
        seg = open(p).read().splitlines()
        args = open(f"{NEW}/{tree}/{name}.args").read().splitlines()
        merged.extend(seg)
        jobs_out.append({"job": name, "first_line": len(merged)-len(seg)+1, "last_line": len(merged), "exit": meta.get("exit"),
                         "start": meta.get("start"), "end": meta.get("end"), "cmd": ["go", "test"] + args,
                         "origin": f"this run ({meta.get('host','?')})", "rev": meta.get("rev")})
    # per-job table
    table = []
    for j in jobs_out:
        seg = merged[j["first_line"]-1:j["last_line"]]
        st, te, c = stats(seg)
        table.append({"job": j["job"], "exit": j.get("exit"), "pass": c["pass"], "fail": c["fail"], "skip": c["skip"],
                      "started_no_terminal": len(st - set(te)), "origin": j["origin"]})
    st, te, c = stats(merged)
    result[tree] = {"jobs": jobs_out, "table": table, "term": te, "started_no_terminal": sorted("%s :: %s" % k for k in st - set(te)),
                    "merged": merged, "superseded": superseded}

def short(k): return k[0].replace("github.com/futureagi/agentcc-gateway/", "") + " :: " + k[1]
B, T = result["base"]["term"], result["tip"]["term"]
diff = {"PASS_TO_FAIL": [], "FAIL_TO_PASS": [], "ABSENT_TO_FAIL": [], "ABSENT_TO_PASS": [], "PASS_TO_ABSENT": [], "FAIL_TO_ABSENT": [],
        "base_fail": [], "tip_fail": []}
for k in sorted(set(B) | set(T)):
    b, t = B.get(k), T.get(k)
    if b == "fail": diff["base_fail"].append(short(k))
    if t == "fail": diff["tip_fail"].append(short(k))
    if b in ("pass", "skip") and t == "fail": diff["PASS_TO_FAIL"].append(short(k))
    elif b == "fail" and t in ("pass", "skip"): diff["FAIL_TO_PASS"].append(short(k))
    elif b is None and t == "fail": diff["ABSENT_TO_FAIL"].append(short(k))
    elif b is None and t is not None: diff["ABSENT_TO_PASS"].append(short(k))
    elif b in ("pass", "skip") and t is None: diff["PASS_TO_ABSENT"].append(short(k))
    elif b == "fail" and t is None: diff["FAIL_TO_ABSENT"].append(short(k))

# server union
union = {}
for tree in ("base", "tip"):
    lst = [l.strip() for l in open(f"{R4}/{tree}-server-list.txt") if re.match(r"^(Test|Example|Fuzz)\w*$", l.strip())]
    top = {k[1] for k, v in result[tree]["term"].items() if k[0] == SERVER and "/" not in k[1]}
    union[tree] = {"listed": len(lst), "with_terminal": len(set(lst) & top), "missing": sorted(set(lst) - top),
                   "unexpected": sorted(top - set(lst))}
# verdict counts
vc = {tree: dict(collections.Counter(result[tree]["term"].values())) for tree in ("base", "tip")}
summary = {"verdicts": vc, "union": union, "diff_counts": {k: len(v) for k, v in diff.items()},
           "started_no_terminal": {t: result[t]["started_no_terminal"][:200] for t in ("base", "tip")},
           "started_no_terminal_count": {t: len(result[t]["started_no_terminal"]) for t in ("base", "tip")},
           "tables": {t: result[t]["table"] for t in ("base", "tip")}}
json.dump(summary, open(f"{OUT}/summary.json", "w"), indent=1)
json.dump(diff, open(f"{OUT}/compare.json", "w"), indent=1)
if "--write" in sys.argv:
    for tree, name in (("base", "base"), ("tip", "head")):
        data = ("\n".join(result[tree]["merged"]) + "\n").encode()
        with gzip.GzipFile(f"{OUT}/{name}.json.gz", "wb", mtime=0) as g: g.write(data)
        sup = []
        for j, seg in result[tree]["superseded"]: sup.extend(seg)
        with gzip.GzipFile(f"{OUT}/{tree}-superseded-noterminal.json.gz", "wb", mtime=0) as g: g.write(("\n".join(sup) + "\n").encode())
    newman = {}
    for tree, name in (("base", "base"), ("tip", "head")):
        p = f"{OUT}/{name}.json.gz"
        newman[tree] = {"rev": man[tree]["rev"], "jobs": result[tree]["jobs"], "lines": len(result[tree]["merged"]),
                        "sha256": hashlib.sha256(open(p, "rb").read()).hexdigest(), "bytes": os.path.getsize(p),
                        "superseded_noterminal": [dict(j, archive=f"{tree}-superseded-noterminal.json.gz") for j, _ in result[tree]["superseded"]]}
    newman["base_superseded"] = man.get("base_superseded")
    json.dump(newman, open(f"{OUT}/manifest.json", "w"), indent=1)
print(json.dumps({"verdicts": vc, "union": {t: {k: (v if not isinstance(v, list) else v[:10]) for k, v in u.items()} for t, u in union.items()},
                  "diff_counts": summary["diff_counts"], "snt": summary["started_no_terminal_count"]}, indent=1))
# strict check for the two heavy roots: their mode/source children must have terminals
strict = {}
for tree in ("base", "tip"):
    te = result[tree]["term"]
    sg = {k[1]: v for k, v in te.items() if k[0] == SERVER and re.match(r"^TestSpendGuardLaunchEnvelopeParity/cat2=(true|false)$", k[1])}
    c2 = {k[1]: v for k, v in te.items() if k[0] == SERVER and re.match(r"^TestCAT2PlanDispatchMatrix/source=[a-z]+/on=(true|false)$", k[1])}
    c2cells = collections.Counter(v for k, v in te.items() if k[0] == SERVER and k[1].startswith("TestCAT2PlanDispatchMatrix/"))
    c2snt = [x for x in result[tree]["started_no_terminal"] if "TestCAT2PlanDispatchMatrix" in x or "TestSpendGuardLaunchEnvelopeParity" in x]
    strict[tree] = {"spendguard_modes": sg, "cat2_source_on": c2, "cat2_all_descendants": dict(c2cells), "heavy_started_no_terminal": len(c2snt)}
print(json.dumps(strict, indent=1))
json.dump(strict, open(f"{OUT}/strict-heavy.json", "w"), indent=1)
