"""dry_report.py <results_dir> <phase> [<phase>...] (stdlib only; python3 -I).

Consolidates the walk.json files of the given phases (smoke, dry) into <results>/dry_report.txt (appended) and
<results>/dry_report-<phases>.json: per walk validity and reasons, and ONE list of every stub UNKNOWN hit
(cell, tree, pass, method, path), every declined path, every third-party host. For phase "dry" it also checks
that every cell ran on every tree. Exit 0 only if every expected walk exists and is valid.
"""
import json
import os
import sys

HERE = os.path.dirname(os.path.abspath(__file__))
CFG = json.load(open(os.path.join(HERE, "cells.json"), encoding="utf-8"))


def main(argv):
    if len(argv) < 2:
        print(__doc__, file=sys.stderr)
        return 2
    res, phases = argv[0], argv[1:]
    wroot = os.path.join(res, "walks")
    walks = []
    for d in sorted(os.listdir(wroot)) if os.path.isdir(wroot) else []:
        if any(d.startswith(p + "-") for p in phases):
            p = os.path.join(wroot, d, "walk.json")
            if os.path.exists(p):
                walks.append(json.load(open(p, encoding="utf-8")))
            else:
                walks.append({"walk": d, "valid": False, "reasons": ["harness: walk.json missing"]})
    missing = []
    if "dry" in phases:
        for c in CFG["cells"]:
            for t in CFG["trees"]:
                name = f"dry-{c['id']}-{t}"
                if not any(w.get("walk") == name for w in walks):
                    missing.append(name)
    unknown, declined, third = set(), set(), set()
    for w in walks:
        for u in w.get("unknown") or []:
            unknown.add((u["m"], u["path"], w.get("cell"), w.get("tree"), u["pass"]))
        for u in w.get("declined") or []:
            declined.add((u["m"], u["path"]))
        for h in w.get("third_party_hosts") or []:
            third.add((h, w.get("tree")))
    ok = bool(walks) and not missing and all(w.get("valid") for w in walks)
    lines = [f"dry report phases={phases} walks={len(walks)} valid={sum(1 for w in walks if w.get('valid'))} "
             f"missing={len(missing)} result={'PASS' if ok else 'STOP'}"]
    for m in missing:
        lines.append(f"MISSING {m}")
    for w in walks:
        lines.append(f"{'ok ' if w.get('valid') else 'BAD'} {w.get('walk')} lcp={w.get('lcp')} lcp_obs={w.get('lcp_observed')} "
                     f"js={w.get('js_bytes')} api={w.get('api_request_count')} "
                     f"hero_img_start={w.get('hero_img_start')} auth_chunk_start={w.get('auth_chunk_start')} "
                     f"reasons={w.get('reasons')}")
    lines.append("UNKNOWN stub paths (method path | cell tree pass):")
    for m, p, c, t, ps in sorted(unknown, key=lambda x: (x[1], x[0], x[2] or "", x[3] or "")):
        lines.append(f"  UNKNOWN {m} {p} | {c} {t} {ps}")
    lines.append("declined (404 by design) paths seen:")
    for m, p in sorted(declined, key=lambda x: (x[1], x[0])):
        lines.append(f"  declined {m} {p}")
    lines.append("third-party hosts by tree:")
    for h, t in sorted(third):
        lines.append(f"  {t} {h}")
    txt = "\n".join(lines) + "\n"
    with open(os.path.join(res, "dry_report.txt"), "a", encoding="utf-8") as f:
        f.write(txt)
    with open(os.path.join(res, f"dry_report-{'-'.join(phases)}.json"), "w", encoding="utf-8") as f:
        json.dump({"phases": phases, "ok": ok, "missing": missing,
                   "unknown": sorted([list(x) for x in unknown]), "declined": sorted([list(x) for x in declined]),
                   "third_party": sorted([list(x) for x in third]),
                   "walks": [{"walk": w.get("walk"), "valid": w.get("valid"), "reasons": w.get("reasons")} for w in walks]},
                  f, indent=1)
    print(txt)
    return 0 if ok else 1


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
