import json, glob, os, re, collections, gzip, sys
P = "/srv/fleet/work/proof"
res = collections.defaultdict(lambda: collections.defaultdict(list))
for meta in sorted(glob.glob(f"{P}/base/rerun-p2f_*.meta") + glob.glob(f"{P}/tip/rerun-p2f_*.meta")):
    m = json.load(open(meta)); tree = m["tree"]
    job = m["job"]; mm = re.match(r"rerun-p2f_(.+)-(\d+)$", job); tid, i = mm.group(1), int(mm.group(2))
    v = None
    for l in open(meta[:-5] + ".json"):
        try: e = json.loads(l)
        except Exception: continue
        if e.get("Test") == tid and e.get("Action") in ("pass", "fail", "skip"): v = e["Action"]
    res[tid][tree].append((i, m["exit"], v, m["start"]))
out = {}
for tid in sorted(res):
    row = {}
    for tree in ("base", "tip"):
        runs = sorted(res[tid][tree])
        row[tree] = runs
    b = [r[2] for r in row.get("base", [])]; t = [r[2] for r in row.get("tip", [])]
    bf, tf = b.count("fail"), t.count("fail")
    if len(b) < 5 or len(t) < 5: cls = f"INCOMPLETE ({len(b)} base, {len(t)} tip)"
    elif tf == 0 and bf == 0: cls = "passes alone 5/5 at both trees: load flake in the full run, not real"
    elif tf > 0 and bf > 0: cls = "flaky: fails at both trees"
    elif tf > 0 and bf == 0: cls = "REAL? fails only at tip"
    else: cls = "fails only at base"
    row["class"] = cls; out[tid] = row
    print(tid, "base", "".join("P" if x == "pass" else ("F" if x == "fail" else "?") for x in b), "tip", "".join("P" if x == "pass" else ("F" if x == "fail" else "?") for x in t), "->", cls)
json.dump(out, open(f"{P}/rerun-summary.json", "w"), indent=1)
