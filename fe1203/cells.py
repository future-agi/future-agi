"""cells.py: shell-facing reader of cells.json (stdlib only, run with python3 -I).

Commands (each prints plain lines; exit 2 on bad usage or an unknown name):
  trees                       BASE TRACE AUTH, one per line
  port <TREE>                 the tree's nginx port
  cells                       every cell id, one per line
  check <CELL> <TREE> [measured]  exit 0 if the cell and tree exist (with "measured": and the tree is
                              one of the cell's two trees), else 2
  dry <TREE>                  every cell id (the dry run walks every cell type on every tree)
  measured <REP>              "<cell> <tree>" lines for measured rep REP (1-based), in run order:
                              for the k-th cell (0-based, cells.json order) the first tree is
                              trees[0] when (REP + k) is odd, else trees[1] (interleaved ABBA across
                              reps and cells), then the other tree.
"""
import json
import os
import sys

HERE = os.path.dirname(os.path.abspath(__file__))


def load():
    with open(os.path.join(HERE, "cells.json"), encoding="utf-8") as f:
        return json.load(f)


def die(msg):
    print(msg, file=sys.stderr)
    sys.exit(2)


def main(argv):
    if not argv:
        die(__doc__)
    c = load()
    cmd, args = argv[0], argv[1:]
    cells = c["cells"]
    ids = [x["id"] for x in cells]
    if len(set(ids)) != len(ids):
        die("duplicate cell ids in cells.json")
    if cmd == "trees":
        for t in c["trees"]:
            print(t)
    elif cmd == "port":
        if len(args) != 1 or args[0] not in c["trees"]:
            die("port <TREE>")
        print(c["trees"][args[0]]["port"])
    elif cmd == "cells":
        for i in ids:
            print(i)
    elif cmd == "check":
        if len(args) not in (2, 3) or (len(args) == 3 and args[2] != "measured"):
            die("check <CELL> <TREE> [measured]")
        cell = next((x for x in cells if x["id"] == args[0]), None)
        if cell is None or args[1] not in c["trees"]:
            die(f"unknown cell or tree: {args}")
        # The dry run walks every cell on every tree; a measured walk must use one of the cell's trees.
        if len(args) == 3 and args[1] not in cell["trees"]:
            die(f"tree {args[1]} is not measured in cell {args[0]}")
        sys.exit(0)
    elif cmd == "dry":
        if len(args) != 1 or args[0] not in c["trees"]:
            die("dry <TREE>")
        for i in ids:
            print(i)
    elif cmd == "measured":
        if len(args) != 1 or not args[0].isdigit() or int(args[0]) < 1:
            die("measured <REP>")
        rep = int(args[0])
        for k, cell in enumerate(cells):
            a, b = cell["trees"]
            order = (a, b) if (rep + k) % 2 == 1 else (b, a)
            for t in order:
                print(f"{cell['id']} {t}")
    else:
        die(f"unknown command {cmd}")


if __name__ == "__main__":
    main(sys.argv[1:])
