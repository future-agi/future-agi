#!/usr/bin/env python3
"""Merge a dev push's per-shard impact files into one test impact map.

Each shard of a dev push records, per test file, the repository files its
tests ran, read and listed (collected_ids.py ImpactRecorder, --ci-impact-map),
and uploads that as impact-data-<suite>-<group>. This merges them, one per
planned leg or no map at all: a missing, extra or unreadable piece stops it
with no output, and the previous map stays the newest. It also adds a static
table of which repository file imports which, read from the checkout.

    merge_impact_map.py PIECES_DIR REPO_ROOT OUT  (env SHARDS, GITHUB_SHA)

The map (version 1):
    sha, built_at        the dev commit the shards tested, and when merged
    tests                every test file seen, sorted; the lists below index it
    opaque               test files that started a Python process or forked
    ran, read, listed    repository path -> the test files that ran a function
                         in it, opened it, or listed it
    session              ran, read and listed outside every test
    importers            repository .py path -> the .py files that import it,
                         directly, or through a package __init__ that does

Standard library only. .github/scripts/ci_impact.py reads it.
"""

import ast
import datetime
import json
import os
import re
import subprocess
import sys
from pathlib import Path

VERSION = 1
BACKEND = "futureagi"


class PieceError(ValueError):
    pass


def planned_legs(shards):
    """The impact-data artifact name of every leg in the shard matrix."""
    legs = [
        f"impact-data-{leg['suite']}-{leg['group']}"
        for leg in json.loads(shards)["include"]
    ]
    if not legs or len(set(legs)) != len(legs):
        raise PieceError("no planned legs, or a leg planned twice")
    return legs


def load_piece(path):
    with open(path, encoding="utf-8", errors="surrogateescape") as handle:
        piece = json.load(handle)
    if piece.get("version") != VERSION:
        raise PieceError(f"{path}: version mismatch")
    paths = piece["paths"]
    if not all(isinstance(p, str) for p in paths):
        raise PieceError(f"{path}: malformed paths")
    for record in [piece["session"], *piece["tests"].values()]:
        for kind in ("ran", "read", "listed"):
            if not all(type(i) is int and 0 <= i < len(paths) for i in record[kind]):
                raise PieceError(f"{path}: index out of range")
        if type(record["opaque"]) is not bool:
            raise PieceError(f"{path}: malformed opaque flag")
    return piece


def merge(pieces):
    """Union of every piece, by test file (one file can span shards)."""
    tests = {}
    session = {"ran": set(), "read": set(), "listed": set()}
    for piece in pieces:
        paths = piece["paths"]
        for kind in session:
            session[kind].update(paths[i] for i in piece["session"][kind])
        for test, record in piece["tests"].items():
            into = tests.setdefault(
                test, {"ran": set(), "read": set(), "listed": set(), "opaque": False}
            )
            for kind in session:
                into[kind].update(paths[i] for i in record[kind])
            into["opaque"] |= record["opaque"]
    return tests, session


def invert(tests, order):
    position = {test: number for number, test in enumerate(order)}
    relations = {"ran": {}, "read": {}, "listed": {}}
    for test, record in tests.items():
        for kind, relation in relations.items():
            for path in record[kind]:
                relation.setdefault(path, []).append(position[test])
    return {
        kind: {path: sorted(found) for path, found in sorted(relation.items())}
        for kind, relation in relations.items()
    }


def module_path(module, files):
    """The repository file of a dotted module under futureagi/, or None."""
    stem = f"{BACKEND}/{module.replace('.', '/')}"
    for candidate in (f"{stem}.py", f"{stem}/__init__.py"):
        if candidate in files:
            return candidate
    return None


def imported(path, source, files):
    """Repository files this file imports, at any depth of its code."""
    # futureagi/a/b/c.py and futureagi/a/b/__init__.py both sit in package a.b.
    package = path.split("/")[1:-1]
    found = set()
    for node in ast.walk(ast.parse(source)):
        if isinstance(node, ast.Import):
            names = [alias.name for alias in node.names]
        elif isinstance(node, ast.ImportFrom):
            if node.level:
                parent = package[: len(package) - node.level + 1]
                base = ".".join(parent + ([node.module] if node.module else []))
            else:
                base = node.module or ""
            names = [base] + [
                f"{base}.{alias.name}" if base else alias.name for alias in node.names
            ]
        else:
            continue
        for name in names:
            if name and (target := module_path(name, files)) and target != path:
                found.add(target)
    return found


def importer_table(files, read):
    """imported path -> importers, with one hop through a package __init__."""
    importers = {}
    for path in sorted(files):
        try:
            targets = imported(path, read(path), files)
        except (SyntaxError, ValueError):
            continue
        for target in targets:
            importers.setdefault(target, set()).add(path)
    # `from tracer.services import x` reaches x through services/__init__.py.
    for path in sorted(files):
        if path.endswith("/__init__.py"):
            for target, found in importers.items():
                if path in found and target != path:
                    found |= importers.get(path, set())
    return {path: sorted(found) for path, found in sorted(importers.items())}


def backend_files(root):
    listing = subprocess.check_output(
        ["git", "-C", str(root), "ls-files", "-z", "--", f"{BACKEND}/*.py"]
    )
    return {os.fsdecode(p) for p in listing.split(b"\0") if p}


def build(pieces, importers, sha, now):
    if not re.fullmatch(r"[0-9a-f]{40}", sha):
        raise PieceError("not a commit sha")
    tests, session = merge(pieces)
    order = sorted(tests)
    relations = invert(tests, order)
    return {
        "version": VERSION,
        "sha": sha,
        "built_at": now.isoformat(),
        "tests": order,
        "opaque": [n for n, test in enumerate(order) if tests[test]["opaque"]],
        **relations,
        "session": {kind: sorted(paths) for kind, paths in session.items()},
        "importers": importers,
    }


def main(argv):
    pieces_dir, root, out = (Path(arg) for arg in argv)
    legs = planned_legs(os.environ["SHARDS"])
    present = (
        {entry.name for entry in pieces_dir.iterdir()} if pieces_dir.is_dir() else set()
    )
    if present != set(legs):
        missing = sorted(set(legs) - present)
        extra = sorted(present - set(legs))
        raise PieceError(
            f"pieces do not match the plan: missing {missing[:5]}, extra {extra[:5]}"
        )
    pieces = [load_piece(pieces_dir / leg / "impact.json") for leg in legs]
    files = backend_files(root)
    importers = importer_table(files, lambda path: (root / path).read_bytes())
    document = build(
        pieces,
        importers,
        os.environ["GITHUB_SHA"],
        datetime.datetime.now(datetime.UTC),
    )
    out.parent.mkdir(parents=True, exist_ok=True)
    out.write_text(json.dumps(document, separators=(",", ":")), encoding="utf-8")
    sys.stdout.write(
        f"Impact map for {document['sha'][:10]}: {len(legs)} legs, "
        f"{len(document['tests'])} test files, {len(document['ran'])} source files run, "
        f"{len(document['opaque'])} opaque, {sum(map(len, document['session'].values()))} session paths, "
        f"{out.stat().st_size} bytes\n"
    )


if __name__ == "__main__":
    try:
        main(sys.argv[1:])
    except PieceError as exc:
        sys.stdout.write(f"::warning title=Impact map::not published: {exc}\n")
        sys.exit(1)
