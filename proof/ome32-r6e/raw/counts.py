#!/usr/bin/env python3
"""Compare the work gate's per-shape counts across run logs; print the table and identity check.
Usage: counts.py LOG... (each a `go test -v -run WorkIsLinear` log)."""
import re, sys
pat = re.compile(r"replacer (\S+) at (\d+) bytes: work (\d+) \(steps (\d+), probes (\d+), probe bytes (\d+)\), (OK|LEAK)")
runs = []
for p in sys.argv[1:]:
    rows = {}
    for line in open(p):
        m = pat.search(line)
        if m:
            sh, size, w, st, pr, pb, lk = m.groups()
            rows[(sh, int(size))] = (int(w), int(st), int(pr), int(pb), lk)
    runs.append(rows)
same = all(r == runs[0] for r in runs)
print(f"runs: {len(runs)}; identical counts across runs: {same}")
print("LEAK/OK at every size in every run:", sorted({v[4] for r in runs for v in r.values()}))
shapes = []
for (sh, _) in runs[0]:
    if sh not in shapes: shapes.append(sh)
print(f"shapes: {len(shapes)} {shapes}")
print("| Shape | 4 MB work (steps + probe bytes) | 16 MB work (steps + probe bytes) | work 16/4 | steps 16/4 | probe bytes 16/4 | probe calls 4 MB / 16 MB | LEAK/OK |")
print("|---|--:|--:|--:|--:|--:|--:|---|")
r = runs[0]
for sh in shapes:
    sizes = sorted(s for (x, s) in r if x == sh)
    a, b = r[(sh, sizes[0])], r[(sh, sizes[1])]
    print(f"| {sh} | {a[0]:,} ({a[1]:,} + {a[3]:,}) | {b[0]:,} ({b[1]:,} + {b[3]:,}) | {b[0]/a[0]:.4f} | {b[1]/a[1]:.4f} | {b[3]/a[3]:.4f} | {a[2]:,} / {b[2]:,} | {a[4]}/{b[4]} |")
