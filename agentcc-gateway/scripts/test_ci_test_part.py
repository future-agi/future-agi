#!/usr/bin/env python3
"""Tests for ci_test_part.py, with a stand-in for the go command."""

from __future__ import annotations

import os
import re
import subprocess
import sys
import tempfile
import unittest
from collections import Counter
from pathlib import Path

SCRIPT = Path(__file__).with_name("ci_test_part.py")
sys.path.insert(0, str(SCRIPT.parent))
import ci_test_part as part  # noqa: E402

# Lists $GO_NAMES, runs what -run matches, and records each package run.
FAKE_GO = """#!/usr/bin/env python3
import json, os, re, sys
args = sys.argv[1:]
names = os.environ["GO_NAMES"].split()
if args[0] == "list":
    known = [n for n in names if args[1] == "./..." or n == args[1]]
    print("\\n".join(known))
    sys.exit(0 if known else 1)
if "-list" in args:
    print("\\n".join([*names, "BenchmarkIgnored", "ok  \\texample/server\\t0.1s"]))
    sys.exit(0)
if "-json" not in args:
    with open(os.environ["GO_LOG"], "a") as log:
        log.write("\\n".join(a for a in args if a in names) + "\\n")
    sys.exit(int(os.environ.get("GO_EXIT", "0")))
pattern = args[args.index("-run") + 1]
print("not json")
for name in names:
    if re.search(pattern, name) and name != os.environ.get("GO_LOSES"):
        print(json.dumps({"Action": "run", "Test": name}))
        print(json.dumps({"Action": "run", "Test": name + "/case"}))
        print(json.dumps({"Action": "output", "Output": f"--- PASS: {name}\\n"}))
sys.exit(int(os.environ.get("GO_EXIT", "0")))
"""


class PartTests(unittest.TestCase):
    def setUp(self) -> None:
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.log = Path(folder.name) / "log"
        go = Path(folder.name) / "go"
        go.write_text(FAKE_GO)
        go.chmod(0o755)
        self.path = f"{folder.name}:{os.environ['PATH']}"

    def run_part(
        self, *args: str, names: list[str], **env: str
    ) -> subprocess.CompletedProcess[str]:
        return subprocess.run(
            [sys.executable, "-I", str(SCRIPT), *args],
            capture_output=True,
            text=True,
            env={
                "PATH": self.path,
                "GO_NAMES": " ".join(names),
                "GO_LOG": str(self.log),
                **env,
            },
        )

    def test_every_name_is_in_exactly_one_part(self) -> None:
        names = [f"TestCase{i}" for i in range(500)]
        for total in (1, 2, 3, 7):
            parts = [part.part_of(names, i, total) for i in range(total)]
            self.assertEqual(Counter(sum(parts, [])), Counter(names))

    def test_a_new_name_moves_no_other(self) -> None:
        names = [f"TestCase{i}" for i in range(50)]
        before = part.part_of(names, 0, 2)
        after = part.part_of(["TestANewOne", *names], 0, 2)
        self.assertEqual([n for n in after if n != "TestANewOne"], before)

    def test_long_patterns_are_split_and_match_each_name_once(self) -> None:
        names = [f"TestCase{i}" for i in range(300)]
        patterns = part.run_patterns(names, limit=400)
        self.assertGreater(len(patterns), 1)
        self.assertLessEqual(max(map(len, patterns)), 400 + len("^()$"))
        for name in names:
            self.assertEqual(sum(bool(re.search(p, name)) for p in patterns), 1)

    def test_the_parts_run_every_test_once(self) -> None:
        names = ["TestA", "TestAB", "FuzzC", "ExampleD", "TestE_f", "TestÜ"]
        shown: list[str] = []
        for index in range(2):
            done = self.run_part(
                "tests", "--index", str(index), "--total", "2", "./server", names=names
            )
            self.assertEqual(done.returncode, 0, done.stdout + done.stderr)
            shown += re.findall(r"--- PASS: (\S+)", done.stdout)
        self.assertEqual(Counter(shown), Counter(names))

    def test_a_test_that_did_not_run_fails_the_part(self) -> None:
        done = self.run_part(
            "tests", "--index", "0", "--total", "1", "./server",
            names=["TestA", "TestB"], GO_LOSES="TestB",
        )
        self.assertEqual(done.returncode, 1)
        self.assertIn("Not run exactly once: TestB", done.stderr)

    def test_a_failed_run_fails_the_part(self) -> None:
        for command in (["tests"], ["packages"]):
            done = self.run_part(
                *command, "--index", "0", "--total", "1", "./...",
                names=["TestA"], GO_EXIT="1",
            )
            self.assertEqual(done.returncode, 1, command)

    def test_the_parts_run_every_package_once_but_the_one_left_out(self) -> None:
        names = [f"example/p{i}" for i in range(20)]
        for index in range(2):
            done = self.run_part(
                "packages", "--index", str(index), "--total", "2",
                "--without", "example/p3", "--flags=-v -count=1", "./...",
                names=names,
            )
            self.assertEqual(done.returncode, 0, done.stdout + done.stderr)
        ran = Counter(self.log.read_text().split())
        self.assertEqual(ran, Counter(n for n in names if n != "example/p3"))

    def test_wrong_use_is_refused(self) -> None:
        for args, message in (
            (["tests", "--index", "2", "--total", "2", "x/a"], "not a part of 2"),
            (["packages", "--index", "0", "--total", "1", "--without", "x/b", "x/a"],
             "x/b is not one of the listed packages"),
        ):
            done = self.run_part(*args, names=["x/a", "x/b"])
            self.assertNotEqual(done.returncode, 0, args)
            self.assertIn(message, done.stderr)

    def test_a_part_with_nothing_to_run_fails(self) -> None:
        codes = [
            self.run_part(
                "tests", "--index", str(i), "--total", "2", "./server", names=["TestA"]
            ).returncode
            for i in range(2)
        ]
        self.assertEqual(sorted(codes), [0, 1])


if __name__ == "__main__":
    unittest.main()
