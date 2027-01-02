#!/usr/bin/env python3
"""Run one part of the gateway's Go tests, for a CI job that is one of several.

    ci_test_part.py packages --index 0 --total 2 --flags="-v -count=1" ./...
    ci_test_part.py tests --index 0 --total 2 --flags="-count=1" ./internal/server

`packages` runs its share of the packages that the patterns name. `tests` runs
its share of the tests of one package. Both ask Go for the full list and take
the names whose checksum falls to this part, so a new package or test always
belongs to exactly one part, and adding one moves no other.

--index and --total are the job's strategy.job-index and strategy.job-total:
the parts are then the jobs that GitHub starts, never a number kept by hand.
Run from the module's folder.
"""

from __future__ import annotations

import argparse
import json
import re
import shlex
import subprocess
import sys
import zlib
from collections import Counter

# What `go test` runs without -bench. `go test -list` names benchmarks too.
RUNNABLE = re.compile(r"(?:Test|Fuzz|Example)\S*")
# Linux takes at most 128 KiB in one argument; a longer -run is split in two runs.
MAX_PATTERN = 100_000


def part_of(names: list[str], index: int, total: int) -> list[str]:
    return [n for n in names if zlib.crc32(n.encode()) % total == index]


def run_patterns(names: list[str], limit: int = MAX_PATTERN) -> list[str]:
    """-run patterns that together match each name once."""
    groups: list[list[str]] = [[]]
    size = 0
    for name in names:
        size += len(name.encode()) + 1
        if groups[-1] and size > limit:
            groups.append([])
            size = len(name.encode()) + 1
        groups[-1].append(name)
    return [f"^({'|'.join(map(re.escape, g))})$" for g in groups if g]


def go_lines(*args: str) -> list[str]:
    done = subprocess.run(["go", *args], stdout=subprocess.PIPE, text=True)
    if done.returncode:
        sys.stdout.write(done.stdout)
        sys.exit(done.returncode)
    return done.stdout.splitlines()


def run_and_record(command: list[str], ran: Counter[str]) -> int:
    """Run `go test -json`, print what `go test -v` would, record top-level tests."""
    with subprocess.Popen(
        command, stdout=subprocess.PIPE, text=True, errors="replace"
    ) as proc:
        assert proc.stdout is not None
        for line in proc.stdout:
            try:
                event = json.loads(line)
            except ValueError:
                event = None
            if not isinstance(event, dict):
                sys.stdout.write(line)
                continue
            sys.stdout.write(event.get("Output", ""))
            test = event.get("Test", "")
            if event.get("Action") == "run" and "/" not in test:
                ran[test] += 1
    return proc.returncode


def packages(args: argparse.Namespace) -> int:
    names = go_lines("list", *args.patterns)
    if args.without:
        (left_out,) = go_lines("list", args.without)
        if left_out not in names:
            sys.exit(f"::error::{args.without} is not one of the listed packages.")
        names.remove(left_out)
    mine = part_of(names, args.index, args.total)
    print(f"Part {args.index + 1} of {args.total}: {len(mine)} of {len(names)} packages.")
    if not mine:
        sys.exit("::error::This part has no packages; use fewer parts.")
    sys.stdout.flush()
    return subprocess.run(["go", "test", *args.flags, *mine]).returncode


def tests(args: argparse.Namespace) -> int:
    (package,) = args.patterns
    names = [n for n in go_lines("test", "-list", ".", package) if RUNNABLE.fullmatch(n)]
    mine = part_of(names, args.index, args.total)
    print(f"Part {args.index + 1} of {args.total}: {len(mine)} of {len(names)} tests.")
    if not mine:
        sys.exit(f"::error::This part has no tests of {package}; use fewer parts.")
    ran: Counter[str] = Counter()
    status = 0
    for pattern in run_patterns(mine):
        sys.stdout.flush()
        command = ["go", "test", "-json", *args.flags, "-run", pattern, package]
        status = run_and_record(command, ran) or status
    if status:
        return status
    if ran != Counter(mine):
        wrong = sorted((Counter(mine) - ran) + (ran - Counter(mine)))
        sys.exit(f"::error::Not run exactly once: {' '.join(wrong)}")
    print(f"Part {args.index + 1} of {args.total}: ran its {len(mine)} tests once each.")
    return 0


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    commands = parser.add_subparsers(required=True)
    for name, run in (("packages", packages), ("tests", tests)):
        command = commands.add_parser(name)
        command.set_defaults(run=run)
        command.add_argument("--index", type=int, required=True)
        command.add_argument("--total", type=int, required=True)
        command.add_argument("--flags", type=shlex.split, default=[])
        if name == "packages":
            command.add_argument("--without", help="a package that other jobs run")
        command.add_argument("patterns", nargs="+" if name == "packages" else 1)
    args = parser.parse_args(argv)
    if not 0 <= args.index < args.total:
        parser.error(f"--index {args.index} is not a part of {args.total}")
    return args.run(args)


if __name__ == "__main__":
    sys.exit(main())
