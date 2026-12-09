"""Q3 marker scan: count, in files and directories, every occurrence of the
synthetic key, the run marker and each seeded secret (and Fernet-token-shaped
strings). Prints counts only; exits 1 when any key, marker or seeded secret
is found.

    QUAL_WORK=<dir> python marker_scan.py <path>...
(the key comes from INTEGRATION_ENCRYPTION_KEY in the test environment, the
marker from QUAL_MARKER or $QUAL_WORK/marker).
"""

import json
import os
import re
import sys
from pathlib import Path

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))

FERNET = re.compile(r"gAAAAA[A-Za-z0-9_-]{40,}")


def needles():
    work = Path(os.environ.get("QUAL_WORK", "."))
    if not os.environ.get("QUAL_MARKER") and (work / "marker").exists():
        os.environ["QUAL_MARKER"] = (work / "marker").read_text().strip()
    import synthetic

    values = set()
    for row in synthetic.webhooks():
        values.add(row["secret"])
        values.add(json.dumps(row["headers"], ensure_ascii=False))
    for row in synthetic.agents():
        values.add(row["api_key"])
    for row in synthetic.org_configs():
        for _f, _p, value, expectation, _m in row["leaves"]:
            if expectation != "unchanged":
                values.add(value)
    values = {v for v in values if v and synthetic.marker() in v}
    key = os.environ.get("INTEGRATION_ENCRYPTION_KEY", "")
    return {"key": [key] if key else [], "marker": [synthetic.marker()], "seeded_secret": sorted(values)}


def scan(paths):
    found = {"files": 0, "key": 0, "marker": 0, "seeded_secret": 0, "fernet_token_shaped": 0}
    hits = {}
    groups = needles()
    assert groups["key"] and groups["marker"], "key and marker are required"
    for root in paths:
        root = Path(root)
        files = [root] if root.is_file() else [p for p in root.rglob("*") if p.is_file()]
        for path in files:
            text = path.read_text(errors="replace")
            found["files"] += 1
            for group, items in groups.items():
                n = sum(text.count(item) for item in items)
                if n:
                    found[group] += n
                    hits.setdefault(str(path), {})[group] = n
            found["fernet_token_shaped"] += len(FERNET.findall(text))
    return found, hits


if __name__ == "__main__":
    counts, where = scan(sys.argv[1:])
    print("QUAL-MARKER-SCAN " + json.dumps(counts, sort_keys=True))
    for path, groups in sorted(where.items()):
        print("QUAL-MARKER-HIT " + json.dumps({"file": path, **groups}, sort_keys=True))
    sys.exit(1 if counts["key"] or counts["marker"] or counts["seeded_secret"] else 0)
