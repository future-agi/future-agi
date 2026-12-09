"""An old (v1.59.1) pod's writes, through the FROM tree's own models.

Run with the FROM tree as the working directory, on its own connection:
    python <this file> --chain A|B --mode once|loop --out <json> [--stop <file>]
``once`` inserts one row and updates one seeded row; ``update`` only updates
one seeded row (already encrypted by the new release); ``loop`` keeps inserting
and updating (autocommit, one statement per write) until the stop file
exists. The out file lists, per row, the last write that COMMITTED as
(id, name, seq) - values are rebuilt from the marker, never written. Prints
counts only.
"""

import argparse
import json
import os
import sys
import time

sys.path.insert(0, os.getcwd())
sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
os.environ.setdefault("DJANGO_SETTINGS_MODULE", "tfc.settings.test")

import django  # noqa: E402

django.setup()

from django.db import close_old_connections  # noqa: E402

import synthetic  # noqa: E402
from accounts.models.organization import Organization  # noqa: E402
from agentcc.models.webhook import AgentccWebhook  # noqa: E402
from simulate.models.agent_definition import AgentDefinition  # noqa: E402


def _seeded(chain):
    rows = synthetic.webhooks() if chain == "A" else synthetic.agents()
    return [r for r in rows if r["name"].endswith("-basic") or "bulk-000" in r["name"]]


def insert(chain, n):
    name = f"oldwriter-{n:05d}"
    org = Organization.objects.get(id=synthetic.org_id(synthetic.ORGS[n % 2]))
    rid = synthetic.row_id("oldwriter" + chain, name)
    if chain == "A":
        AgentccWebhook.objects.create(
            id=rid, organization=org, name=name, url=f"https://hooks.example.com/ow/{n}",
            secret=synthetic.old_writer_secret("a", name, 0), headers=synthetic.old_writer_headers(name, 0),
        )
    else:
        AgentDefinition.objects.create(
            id=rid, organization=org, agent_name=name, inbound=False,
            api_key=synthetic.old_writer_secret("b", name, 0),
        )
    return rid, name


def update(chain, rid, name, seq):
    if chain == "A":
        row = AgentccWebhook.objects.get(id=rid)
        row.secret = synthetic.old_writer_secret("a", name, seq)
        row.headers = synthetic.old_writer_headers(name, seq)
        row.save()
    else:
        row = AgentDefinition.objects.get(id=rid)
        row.api_key = synthetic.old_writer_secret("b", name, seq)
        row.save()


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--chain", choices=["A", "B"], required=True)
    parser.add_argument("--mode", choices=["once", "update", "loop"], required=True)
    parser.add_argument("--out", required=True)
    parser.add_argument("--stop", default="")
    args = parser.parse_args()
    committed = {}  # id -> {"id", "name", "seq"}
    counts = {"inserts": 0, "updates": 0, "errors": 0}
    seeded = _seeded(args.chain)
    n = 0
    while True:
        for op in (("update",) if args.mode == "update" else ("insert", "update")):
            try:
                if op == "insert":
                    rid, name = insert(args.chain, n)
                    committed[rid] = {"id": rid, "name": name, "seq": 0}
                    counts["inserts"] += 1
                else:
                    target = seeded[n % len(seeded)]
                    seq = committed.get(target["id"], {"seq": 0})["seq"] + 1
                    update(args.chain, target["id"], target["name"], seq)
                    committed[target["id"]] = {"id": target["id"], "name": target["name"], "seq": seq}
                    counts["updates"] += 1
            except Exception as error:  # an old pod's write failing (e.g. column dropped)
                counts["errors"] += 1
                counts.setdefault("error_kinds", {}).setdefault(type(error).__name__, 0)
                counts["error_kinds"][type(error).__name__] += 1
                close_old_connections()
        n += 1
        if args.mode in ("once", "update") or (args.stop and os.path.exists(args.stop)):
            break
        time.sleep(0.05)
    key = "webhooks" if args.chain == "A" else "agents"
    with open(args.out, "w") as handle:
        json.dump({key: sorted(committed.values(), key=lambda r: r["id"])}, handle)
    print("QUAL-WRITER " + json.dumps(counts, sort_keys=True))


if __name__ == "__main__":
    main()
