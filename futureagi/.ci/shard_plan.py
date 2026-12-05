#!/usr/bin/env python3
"""Which test files each Backend CI leg collects, planned once per run.

    shard_plan.py plan ROOT SHARDS_JSON DURATIONS OUT

Each pytest leg used to collect the whole suite (about 2.5 minutes) and then
keep the group pytest-split gave it. The plan job now assigns test FILES to
the legs of each suite once, from the run's pinned timings (after the duration
floors), and publishes the assignment. Every leg then collects only its own
files (collected_ids.py --ci-shard-plan): pytest never imports the others.

pytest-split plans single tests, which spreads the small tests of one file
over most legs, so every leg would still import nearly every file. Here a
whole file is the unit: its module and class fixtures set up once, in one leg.
A file heavier than a quarter of a leg's fair share (SPLIT_SHARE; the Metrics
busy-guard file holds a 20-minute test and a 5-minute one) is split by test
instead, like pytest-split would, and only the legs that run part of it
collect it. Its tests without a time (new ones, and ids too long to keep a
time) run in its "home" leg: the least loaded of the legs that collect it.

Every suite assigns EVERY test file to exactly one of its legs, also files
whose tests that suite deselects with -m: a leg collects its files and its
suite's marker term keeps that suite's tests, so no test can depend on this
plan knowing which suite a file belongs to. The assignment is total: a file
the plan does not list (one the plan job cannot see, such as a private
package's tests) goes to the leg picked from the sha256 of its path, which
every leg computes the same way. Correctness never rests on the weights;
check_collected_ids.py --legs proves the partition on every run.

The saved timings keep the time of every test they ever held, also tests
since deleted or renamed. pytest-split plans only over collected tests; this
plan cannot collect, so it drops the times of files that are not on disk
(except under PRIVATE_TREES, which the plan job does not check out). A
renamed test inside a file that still exists keeps its old time, so after
planning every leg is given at least one whole file of its own suite that is
on disk, preferring files with a time in that suite (cover). A leg then never
holds only phantom work, which would leave it nothing to run (pytest exits 5).
When a suite has fewer such files than legs, there is no plan, and every leg
collects the whole suite as before.

Known remaining cost: every suite spreads every file over its legs, so an
agentic-eval leg imports about half of all test files although its marker
term keeps only ee/tests/agentic_eval/. Assigning each suite only its own
files would save more, at the price of a per-suite reference in the
partition check.

Weights only balance the legs. A file weighs, in a suite, the recorded times
of the tests that suite runs there (tracer/tests/conftest.py and
ee/tests/agentic_eval/conftest.py mark whole modules; their rules are read
from those files), plus an even share of COLLECTION_SECONDS, so that the files
of other suites, which cost only their import, spread over the legs too.
Planning is largest first onto the least loaded leg, ties to the lower leg:
pytest-split's least_duration, applied to files. Standard library only.
"""

import ast
import configparser
import fnmatch
import hashlib
import heapq
import json
import math
import os
import posixpath
import re
import sys

SCHEMA = 1
# The suites of the shard matrix (backend-ci.yml, changes job).
SUITES = ("main", "metrics", "agentic_eval")
# What one leg spent collecting the whole suite (backend-ci.yml env notes).
# Spread over every test file, it is each file's weight in a suite that runs
# none of its tests.
COLLECTION_SECONDS = 150.0
# A file heavier than this part of a leg's fair share is split by test.
# Largest-first leaves the legs at most one unit apart, so whole files above
# it could leave one leg up to that much longer than the others.
SPLIT_SHARE = 0.25
AGENTIC_EVAL_DIR = "ee/tests/agentic_eval/"
METRICS_DIR = "tracer/tests"
METRICS_CONFTEST = METRICS_DIR + "/conftest.py"
# The shard step's own --ignore, beside pytest.ini's addopts.
WORKFLOW_IGNORES = ("tests/stress",)
# Trees the plan job does not check out (the EE package, checkout-ee puts it
# in futureagi/ee/cloud on internal runs). Their timed files keep their time;
# every other timed file must be on disk.
PRIVATE_TREES = ("ee/cloud/",)
DIGEST = re.compile(r"[0-9a-f]{24}")


def node_digest(nodeid):
    """collected_ids.py's record key: the first 24 hex digits of the id's sha256."""
    return hashlib.sha256(nodeid.encode("utf-8", "surrogateescape")).hexdigest()[:24]


def file_of(nodeid):
    """The test file of a node id (relative to the pytest root)."""
    return nodeid.split("::", 1)[0]


def fallback_leg(path, splits):
    """The leg of a file the plan does not list; every leg computes the same."""
    digest = hashlib.sha256(path.encode("utf-8", "surrogateescape")).hexdigest()
    return int(digest[:16], 16) % splits + 1


def metrics_rule(root):
    """(module patterns, excluded names) of the Metrics suite, read from the
    conftest that marks it, so the two cannot drift apart."""
    with open(os.path.join(root, METRICS_CONFTEST), encoding="utf-8") as handle:
        tree = ast.parse(handle.read())
    found = {}
    for node in tree.body:
        if (
            isinstance(node, ast.Assign)
            and len(node.targets) == 1
            and isinstance(node.targets[0], ast.Name)
            and node.targets[0].id
            in ("METRICS_SUITE_MODULES", "NOT_METRICS_SUITE_MODULES")
        ):
            found[node.targets[0].id] = ast.literal_eval(node.value)
    try:
        patterns = found["METRICS_SUITE_MODULES"]
        excluded = found["NOT_METRICS_SUITE_MODULES"]
    except KeyError as exc:
        raise ValueError(f"{METRICS_CONFTEST} no longer assigns {exc}") from None
    for value in (patterns, excluded):
        if not isinstance(value, (tuple, list)) or not all(
            isinstance(name, str) and name for name in value
        ):
            raise ValueError(f"{METRICS_CONFTEST}: expected tuples of module names")
    if not patterns:
        raise ValueError(f"{METRICS_CONFTEST}: no Metrics module pattern")
    return tuple(patterns), frozenset(excluded)


def suite_of(path, rule):
    """The suite whose marker term selects the tests of a file (for weights only)."""
    patterns, excluded = rule
    if path.startswith(AGENTIC_EVAL_DIR):
        return "agentic_eval"
    directory, name = posixpath.split(path)
    if (
        directory == METRICS_DIR
        and name not in excluded
        and any(fnmatch.fnmatchcase(name, pattern) for pattern in patterns)
    ):
        return "metrics"
    return "main"


def ini_rules(root):
    """(python_files patterns, norecursedirs patterns, ignored paths) of pytest.ini."""
    ini = configparser.ConfigParser(interpolation=None)
    if not ini.read(os.path.join(root, "pytest.ini"), encoding="utf-8"):
        raise ValueError(f"no pytest.ini in {root}")
    section = ini["pytest"]
    files = section.get("python_files", "test_*.py").split()
    skipped = section.get("norecursedirs", "").split()
    ignored = [
        option.split("=", 1)[1].rstrip("/")
        for option in section.get("addopts", "").split()
        if option.startswith("--ignore=")
    ]
    return files, skipped, (*ignored, *WORKFLOW_IGNORES)


def on_disk(root, path):
    """Whether the test file at path (relative to ROOT) exists in this checkout."""
    return os.path.isfile(os.path.join(root, *path.split("/")))


def live_durations(root, durations):
    """The timings of tests whose file is on disk, or under PRIVATE_TREES.

    The timings merge never forgets a test, so a deleted or renamed file
    keeps its time forever; planned as real work, a heavy one could take a
    leg of its own that then collects nothing.
    """
    return {
        nodeid: seconds
        for nodeid, seconds in durations.items()
        if file_of(nodeid).startswith(PRIVATE_TREES) or on_disk(root, file_of(nodeid))
    }


def test_files(root, durations):
    """Every test file pytest may collect under ROOT, and every file with a time.

    An extra file costs only a small weight; a missing one still has a leg
    (fallback_leg). build passes only live_durations.
    """
    patterns, skipped, ignored = ini_rules(root)
    found = set()
    for directory, subdirs, names in os.walk(root):
        relative = os.path.relpath(directory, root)
        relative = "" if relative == "." else relative.replace(os.sep, "/") + "/"
        subdirs[:] = sorted(
            name
            for name in subdirs
            if not any(fnmatch.fnmatch(name, pattern) for pattern in skipped)
            and (relative + name) not in ignored
        )
        for name in names:
            if any(fnmatch.fnmatch(name, pattern) for pattern in patterns):
                found.add(relative + name)
    found.update(file_of(nodeid) for nodeid in durations)
    return sorted(found)


def least_loaded(units, splits):
    """Largest unit first onto the least loaded leg, ties to the lower leg.

    units: (seconds, key) pairs. Returns ({key: leg}, [seconds per leg]).
    """
    heap = [(0.0, leg) for leg in range(1, splits + 1)]
    assigned = {}
    for seconds, key in sorted(units, key=lambda unit: (-unit[0], unit[1])):
        load, leg = heapq.heappop(heap)
        assigned[key] = leg
        heapq.heappush(heap, (load + seconds, leg))
    loads = [0.0] * splits
    for load, leg in heap:
        loads[leg - 1] = load
    return assigned, loads


def cover(suite, splits, candidates, assigned, loads, weight):
    """Give every leg at least one of the candidate whole files.

    candidates: whole files of this suite on disk. A leg without one takes
    the lightest candidate of the leg holding the most (ties to the lower
    leg). While some leg has none, a leg holds two or more, so this ends.
    ValueError when there are fewer candidates than legs.
    """
    if len(candidates) < splits:
        raise ValueError(
            f"{suite}: {len(candidates)} test files of its own on disk for {splits} legs;"
            " a leg could collect nothing"
        )
    held = {leg: [] for leg in range(1, splits + 1)}
    for path in candidates:
        held[assigned[("file", path)]].append(path)
    for leg in range(1, splits + 1):
        if held[leg]:
            continue
        donor = max(held, key=lambda other: (len(held[other]), -other))
        path = min(held[donor], key=lambda name: (weight[name], name))
        held[donor].remove(path)
        held[leg].append(path)
        assigned[("file", path)] = leg
        loads[donor - 1] -= weight[path]
        loads[leg - 1] += weight[path]


def plan_suite(suite, splits, files, durations, rule, present):
    """One suite's assignment and the seconds it plans for each leg.

    present: the files of `files` that are on disk.
    """
    timed = {}
    for nodeid, seconds in durations.items():
        path = file_of(nodeid)
        if suite_of(path, rule) == suite:
            timed.setdefault(path, {})[nodeid] = float(seconds)
    share = COLLECTION_SECONDS / max(len(files), 1)
    weight = {path: share + sum(timed.get(path, {}).values()) for path in files}
    limit = SPLIT_SHARE * sum(weight.values()) / splits
    units = []
    split_paths = []
    for path in files:
        tests = timed.get(path, {})
        if splits > 1 and len(tests) > 1 and weight[path] > limit:
            split_paths.append(path)
            units.extend(
                (seconds, ("test", path, nodeid)) for nodeid, seconds in tests.items()
            )
        else:
            units.append((weight[path], ("file", path)))
    assigned, loads = least_loaded(units, splits)
    # A recorded test of a split file may no longer exist (renamed), so a leg
    # holding only such tests would collect nothing. Prefer files with a time
    # in this suite (they ran); without enough, any file of the suite.
    split_set = set(split_paths)
    own = [
        path
        for path in files
        if path in present and path not in split_set and suite_of(path, rule) == suite
    ]
    ran = [path for path in own if timed.get(path)]
    cover(suite, splits, ran if len(ran) >= splits else own, assigned, loads, weight)
    entry = {"splits": splits, "files": {}, "split": {}}
    for key, leg in assigned.items():
        if key[0] == "file":
            entry["files"][key[1]] = leg
    for path in split_paths:
        items = {}
        for nodeid in timed[path]:
            digest = node_digest(nodeid)
            if digest in items:
                raise ValueError(f"two tests of {path} share the record key {digest}")
            items[digest] = assigned[("test", path, nodeid)]
        # Tests without a time (new ones, or ids too long to keep a time) run
        # in the least loaded leg that collects the file anyway, not beside
        # the heaviest test on the longest leg.
        home = min(set(items.values()), key=lambda leg: (loads[leg - 1], leg))
        entry["split"][path] = {
            "home": home,
            "legs": sorted({home, *items.values()}),
            "items": items,
        }
    return entry, loads


def read_durations(path):
    with open(path, encoding="utf-8") as handle:
        durations = json.load(handle)
    if not isinstance(durations, dict) or not all(
        isinstance(nodeid, str)
        and nodeid
        and isinstance(seconds, (int, float))
        and not isinstance(seconds, bool)
        and math.isfinite(seconds)
        and seconds >= 0
        for nodeid, seconds in durations.items()
    ):
        raise ValueError(f"{path}: not a test-to-seconds object")
    return durations


def matrix_splits(shards):
    """{suite: legs} of the shard matrix; every suite's legs numbered 1..n once."""
    legs = shards.get("include") if isinstance(shards, dict) else None
    if not isinstance(legs, list) or not legs:
        raise ValueError("the shard matrix has no leg")
    splits, groups = {}, {}
    for leg in legs:
        suite, count, group = leg.get("suite"), leg.get("splits"), leg.get("group")
        if suite not in SUITES:
            raise ValueError(f"unknown suite {suite!r}")
        if (
            type(count) is not int
            or count < 1
            or splits.setdefault(suite, count) != count
        ):
            raise ValueError(f"{suite}: inconsistent leg count {count!r}")
        groups.setdefault(suite, []).append(group)
    for suite, count in splits.items():
        if sorted(groups[suite]) != list(range(1, count + 1)):
            raise ValueError(f"{suite}: legs {groups[suite]!r} are not 1..{count}")
    return splits


def build(root, shards, durations):
    """The plan and, per suite, the planned seconds of each leg."""
    rule = metrics_rule(root)
    durations = live_durations(root, durations)
    files = test_files(root, durations)
    present = frozenset(path for path in files if on_disk(root, path))
    plan = {"schema": SCHEMA, "suites": {}}
    loads = {}
    for suite, splits in sorted(matrix_splits(shards).items()):
        plan["suites"][suite], loads[suite] = plan_suite(
            suite, splits, files, durations, rule, present
        )
    return plan, loads


def serialize(plan):
    return json.dumps(plan, sort_keys=True, separators=(",", ":")) + "\n"


def _leg(value, legs):
    return type(value) is int and value in legs


def validate(plan):
    """The plan, or ValueError: a leg never acts on a malformed assignment."""
    if not isinstance(plan, dict):
        raise ValueError("not a shard plan")
    suites = plan.get("suites")
    if plan.get("schema") != SCHEMA or not isinstance(suites, dict) or not suites:
        raise ValueError("not a shard plan")
    for suite, entry in suites.items():
        if suite not in SUITES or not isinstance(entry, dict):
            raise ValueError(f"unknown suite {suite!r} in the shard plan")
        splits = entry.get("splits")
        if type(splits) is not int or splits < 1:
            raise ValueError(f"{suite}: leg count {splits!r}")
        legs = range(1, splits + 1)
        files, split = entry.get("files"), entry.get("split")
        if not isinstance(files, dict) or not isinstance(split, dict):
            raise ValueError(f"{suite}: files and split are objects")
        for path, leg in files.items():
            if not isinstance(path, str) or not path or not _leg(leg, legs):
                raise ValueError(f"{suite}: {path!r} -> {leg!r}")
        for path, part in split.items():
            if (
                not isinstance(path, str)
                or not path
                or path in files
                or not isinstance(part, dict)
            ):
                raise ValueError(f"{suite}: split file {path!r}")
            home, its_legs, items = (
                part.get("home"),
                part.get("legs"),
                part.get("items"),
            )
            if (
                not _leg(home, legs)
                or not isinstance(its_legs, list)
                or not all(_leg(leg, legs) for leg in its_legs)
                or its_legs != sorted(set(its_legs))
                or home not in its_legs
                or not isinstance(items, dict)
                or not all(
                    isinstance(key, str)
                    and DIGEST.fullmatch(key)
                    and _leg(leg, legs)
                    and leg in its_legs
                    for key, leg in items.items()
                )
            ):
                raise ValueError(f"{suite}: split file {path!r}")
    return plan


def load(path):
    with open(path, encoding="utf-8") as handle:
        return validate(json.load(handle))


def suite_plan(plan, suite, splits=None):
    """One suite's assignment; ValueError when the plan does not fit the leg."""
    entry = plan["suites"].get(suite)
    if entry is None:
        raise ValueError(f"the shard plan has no suite {suite!r}")
    if splits is not None and entry["splits"] != splits:
        raise ValueError(
            f"the shard plan has {entry['splits']} legs for {suite}, the matrix {splits}"
        )
    return entry


def file_leg(entry, path):
    """The leg of a file that is not split by test."""
    return entry["files"].get(path) or fallback_leg(path, entry["splits"])


def collects(entry, path, group):
    """Whether this leg collects the test file at path (relative to the pytest root)."""
    part = entry["split"].get(path)
    if part is not None:
        return group in part["legs"]
    return file_leg(entry, path) == group


def leg_of(entry, path, digest):
    """The one leg that runs the test with this record key in this file."""
    part = entry["split"].get(path)
    if part is not None:
        return part["items"].get(digest, part["home"])
    return file_leg(entry, path)


def main(argv=None):
    argv = sys.argv[1:] if argv is None else argv
    if len(argv) != 5 or argv[0] != "plan":
        sys.stderr.write(__doc__ or "")
        return 2
    _, root, shards, durations_path, out = argv
    try:
        plan, loads = build(root, json.loads(shards), read_durations(durations_path))
        text = serialize(plan)
        validate(json.loads(text))
    except (
        OSError,
        ValueError,
        KeyError,
        TypeError,
        AttributeError,
        SyntaxError,
    ) as exc:
        sys.stderr.write(f"shard plan: {exc}\n")
        return 1
    directory = os.path.dirname(out)
    if directory:
        os.makedirs(directory, exist_ok=True)
    with open(out, "w", encoding="utf-8") as handle:
        handle.write(text)
    for suite, entry in sorted(plan["suites"].items()):
        sys.stdout.write(
            f"{suite}: {entry['splits']} legs, {len(entry['files'])} whole files,"
            f" {len(entry['split'])} split by test; planned seconds per leg"
            f" {min(loads[suite]):.0f} to {max(loads[suite]):.0f}\n"
        )
    return 0


if __name__ == "__main__":
    sys.exit(main())
