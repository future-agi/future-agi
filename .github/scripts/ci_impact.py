"""Log what coverage-based backend test selection would skip. Log mode only.

The impact-log job of Backend CI executes this file's blob from the event's
base, as the changes job does ci_scope.py. It runs after the shards and
changes nothing they run: it reads the run's own plan timings, the main
suite's inventory and the shard receipts, and writes, for each arm, the test
files it would have skipped, the test-minutes it would have run, and the
failing tests it would have skipped.

    arm 0  changed test files + cheap core. No map: the control.
    arm 1  arm 0 + the test files the map saw run, read or list a changed
           path, the opaque test files, and the area of an unmapped source.
    arm 2  arm 1 + for a declaration-level edit, the test files that ran a
           function in a file that imports the changed file (one hop).

An arm runs the whole main suite (it skips nothing) when the change reaches a
global input, a migration or the ClickHouse schema; when the map is missing,
stale or saw the path outside every test (arms 1 and 2); or when it would
select FULL_SHARE or more of the main suite's time. Unknown inputs widen the
plan, as in ci_scope.py: a test file the timings or the map do not know runs.

Standard library and ci_scope.py only. Every path is relative to the
repository root.
"""

import argparse
import ast
import datetime
import fnmatch
import hashlib
import io
import json
import os
import random
import re
import subprocess
import sys
import zipfile
from pathlib import Path

# python3 -I leaves the script's directory off sys.path. The impact-log job
# writes the same base's ci_scope.py blob next to this one.
sys.path.insert(0, str(Path(__file__).resolve().parent))
import ci_scope  # noqa: E402

VERSION = 1
BACKEND = "futureagi/"
# A test file this fast runs in every arm: four in five test files cost
# nothing, so selection only decides about the slow ones.
CHEAP_SECONDS = 5.0
# At or above this share of the main suite's time an arm runs all of it.
FULL_SHARE = 0.6
MAP_ARTIFACT = "test-impact-map"
MAP_MEMBER = "impact-map.json"
MAP_MAX_AGE = datetime.timedelta(hours=24)
MAP_MAX_BYTES = 64 << 20
# Newest map artifacts tried before giving up (two REST calls each).
MAP_CANDIDATES = 3
# What every backend test may read: a change here reaches every test.
# ci_scope.py's GLOBAL_INPUTS (the global half of METRICS_INPUTS), plus this
# file.
GLOBAL_INPUTS = ci_scope.GLOBAL_INPUTS + (".github/scripts/ci_impact.py",)
# Files whose top-level statements register things other files look up by
# name (routes, apps, admin, signal receivers). A change selects their area.
REGISTRATION = re.compile(r"(urls|apps|admin|signals[^/]*)\.py")


class MapError(ValueError):
    """Why no map was used; safe to print in a public log."""


def matches(pattern, path):
    if pattern.endswith("/**"):
        return path.startswith(pattern[:-2])
    return fnmatch.fnmatchcase(path, pattern)


def full_input(path):
    """Why a change to this path reaches every backend test, or None."""
    if any(matches(pattern, path) for pattern in GLOBAL_INPUTS):
        return "global input"
    if path.startswith(BACKEND) and "/migrations/" in path:
        return "migration"
    if path.startswith("futureagi/tracer/services/clickhouse/") and "/schema/" in path:
        return "ClickHouse schema"
    return None


def area(path):
    """futureagi/<app>/ (futureagi/ee/<app>/ inside ee), or None."""
    parts = path.split("/")
    if parts[0] != "futureagi" or len(parts) < 3:
        return None
    depth = 3 if parts[1] == "ee" and len(parts) > 3 else 2
    return "/".join(parts[:depth]) + "/"


def test_file(nodeid):
    """The repository path of a pytest id (ids are relative to futureagi/)."""
    return BACKEND + nodeid.split("::", 1)[0]


def file_seconds(timings, files):
    """Seconds per test file from a .test_durations object, for these files."""
    seconds = {}
    for nodeid, value in timings.items():
        path = test_file(nodeid)
        if path in files:
            seconds[path] = seconds.get(path, 0.0) + float(value)
    return seconds


class Impact:
    """The merged map of one dev push (futureagi/.ci/merge_impact_map.py)."""

    def __init__(self, document):
        if document.get("version") != VERSION:
            raise MapError("map version mismatch")
        tests = document["tests"]

        def relation(name):
            return {
                path: {tests[index] for index in indices}
                for path, indices in document[name].items()
            }

        self.sha = document["sha"]
        self.built_at = document["built_at"]
        self.tests = set(tests)
        self.opaque = {tests[index] for index in document["opaque"]}
        self.ran = relation("ran")
        self.read = relation("read")
        self.listed = relation("listed")
        session = document["session"]
        self.session = set(session["ran"]) | set(session["read"])
        self.session_listed = set(session["listed"])
        self.importers = {
            path: set(found) for path, found in document["importers"].items()
        }

    def global_reason(self, path):
        if path in self.session:
            return f"session input: {path}"
        for directory in self.session_listed:
            if path.startswith(directory + "/"):
                return f"session listing: {directory}"
        return None

    def readers(self, path):
        found = set(self.read.get(path, ()))
        for directory, tests in self.listed.items():
            if path.startswith(directory + "/"):
                found |= tests
        return found


def declarations(source):
    """What a file declares outside function bodies, for comparing two versions.

    Imports and docstrings are left out. A function or class is keyed by its
    scope and name: its value is what is evaluated where it is defined (the
    decorators and defaults, or the class header). Any other statement at
    module or class level is kept whole.
    """
    found = {}
    statements = []

    def walk(body, scope):
        for position, node in enumerate(body):
            if isinstance(node, (ast.Import, ast.ImportFrom)):
                continue
            if (
                position == 0
                and isinstance(node, ast.Expr)
                and isinstance(node.value, ast.Constant)
                and isinstance(node.value.value, str)
            ):
                continue
            if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
                header = [*node.decorator_list, *node.args.defaults, *node.args.kw_defaults]
                found[(scope, node.name)] = repr(
                    [ast.dump(part) for part in header if part is not None]
                )
            elif isinstance(node, ast.ClassDef):
                header = [*node.decorator_list, *node.bases, *node.keywords]
                found[(scope, node.name)] = repr([ast.dump(part) for part in header])
                walk(node.body, f"{scope}.{node.name}")
            else:
                statements.append((scope, ast.dump(node)))

    walk(ast.parse(source).body, "")
    return found, sorted(statements)


def declaration_changed(before, after):
    """True when the edit changes more than function bodies, imports and docstrings.

    A file the head adds declares only new things (False); a deleted file or
    one either side cannot parse counts as changed.
    """
    if before is None:
        return False
    if after is None:
        return True
    try:
        old_names, old_statements = declarations(before)
        new_names, new_statements = declarations(after)
    except (SyntaxError, ValueError):
        return True
    if old_statements != new_statements:
        return True
    # A new definition is not a change to an existing declaration.
    return any(new_names.get(key) != value for key, value in old_names.items())


def full_run(arm, reason, total):
    return {
        "arm": arm,
        "full": reason,
        "selected_seconds": round(total, 1),
        "main_seconds": round(total, 1),
        "skipped": [],
        "rules": {},
        "why": {},
    }


def select(arm, paths, main, seconds, impact=None, on_base=None, changed_declaration=None):
    """One arm's selection over the main suite's test files.

    paths: the changed paths. main: every main-suite test file. seconds: the
    plan's seconds per test file (absent means unknown). impact: the map, for
    arms 1 and 2. on_base(path): the path exists on the policy base.
    changed_declaration(path): declaration_changed for that file's edit.
    """
    total = sum(seconds.get(path, 0.0) for path in main)

    def full(reason):
        return full_run(arm, reason, total)

    for path in sorted(paths):
        if reason := full_input(path):
            return full(f"{reason}: {path}")
    if arm > 0:
        if impact is None:
            return full("no usable map")
        for path in sorted(paths):
            if reason := impact.global_reason(path):
                return full(reason)

    why = {}

    def add(files, rule):
        for path in files:
            if path in main and path not in why:
                why[path] = rule

    add((path for path in main if path not in seconds), "untimed")
    add(
        (path for path in main if seconds.get(path, 0.0) <= CHEAP_SECONDS),
        "cheap",
    )
    if arm > 0:
        add((path for path in main if path not in impact.tests), "unmapped test")
    for path in sorted(paths):
        add([path], "changed test")
        if path.endswith("/conftest.py") and path.startswith(BACKEND):
            directory = path[: -len("conftest.py")]
            add((test for test in main if test.startswith(directory)), "conftest")

    if arm > 0:
        backend_python = sorted(
            path for path in paths if path.startswith(BACKEND) and path.endswith(".py")
        )
        for path in sorted(paths):
            name = path.rsplit("/", 1)[-1]
            directory = area(path)
            if path.endswith(".py"):
                if tests := impact.ran.get(path):
                    add(sorted(tests), "executed")
                elif path.startswith(BACKEND) and path not in main:
                    if directory is None:
                        # futureagi/manage.py: no app to widen to.
                        if on_base(path):
                            return full(f"unmapped source outside an app: {path}")
                    elif on_base(path):
                        add((test for test in main if test.startswith(directory)), "unmapped source")
                    elif REGISTRATION.fullmatch(name):
                        add((test for test in main if test.startswith(directory)), "registration")
            else:
                readers = impact.readers(path)
                add(sorted(readers), "read")
                if path.startswith(BACKEND):
                    areas = {area(test) for test in readers} - {None}
                    add((test for test in main if area(test) in areas), "read area")
        if backend_python:
            add(sorted(impact.opaque), "opaque")
        if arm > 1:
            for path in backend_python:
                if not changed_declaration(path):
                    continue
                for importer in sorted(impact.importers.get(path, ())):
                    add(sorted(impact.ran.get(importer, ())), "importer")
                directory = area(path)
                if directory and REGISTRATION.fullmatch(path.rsplit("/", 1)[-1]):
                    add((test for test in main if test.startswith(directory)), "registration")

    chosen = sum(seconds.get(path, 0.0) for path in why)
    if total and chosen >= FULL_SHARE * total:
        return full(f"selected {chosen / total:.0%} of the main suite")
    rules = {}
    for rule in why.values():
        rules[rule] = rules.get(rule, 0) + 1
    return {
        "arm": arm,
        "full": None,
        "selected_seconds": round(chosen, 1),
        "main_seconds": round(total, 1),
        "skipped": sorted(main - why.keys()),
        "rules": rules,
        # Cheap and untimed files are counted, not listed.
        "why": {
            path: rule
            for path, rule in sorted(why.items())
            if rule not in ("cheap", "untimed", "unmapped test")
        },
    }


# --- Inputs from the run ----------------------------------------------------


def git(*args):
    return subprocess.check_output(["git", *args])


def changed_paths(scope):
    """The changed paths exactly as ci_scope.py read them, or None if unknown."""
    start, head = scope.get("diff_base"), scope.get("diff_head")
    base, tested = scope.get("policy_base"), scope.get("tested_commit")
    if not all(isinstance(value, str) and re.fullmatch(r"[0-9a-f]{40}", value) for value in (start, head, base, tested)):
        return None
    paths = set()
    for old, new in ((start, head), (base, tested)):
        data = git("diff", "--no-ext-diff", "--no-renames", "--ignore-submodules=none", "--name-only", "-z", old, new, "--")
        if data and not data.endswith(b"\0"):
            raise ValueError("incomplete path list")
        paths |= {os.fsdecode(path) for path in data.split(b"\0")[:-1]}
    return paths


def blob(revision, path):
    """The file's bytes at a revision, or None when it does not exist there."""
    result = subprocess.run(["git", "cat-file", "blob", f"{revision}:{path}"], capture_output=True)
    return result.stdout if result.returncode == 0 else None


def rows(path):
    if not path.is_file():
        return None
    with open(path, encoding="utf-8") as handle:
        return [json.loads(line) for line in handle if line.strip()]


def main_inventory(receipts):
    """The main suite's test files, unioned across its shard inventories (eligible.json)."""
    paths = sorted(receipts.glob("collected-ids-main-*/eligible.json"))
    if not paths:
        raise FileNotFoundError(receipts / "collected-ids-main-1" / "eligible.json")
    files = set()
    for path in paths:
        with open(path, encoding="utf-8") as handle:
            files.update(test_file(label) for _key, label, _expected in json.load(handle))
    return files


def failures(receipts):
    """Every main-suite test with a failed phase in its shard's first pass.

    retry is what the shard's one re-run did with it: failed, passed, missing
    (the re-run has no row for it) or null (no re-run: more than 10 failures,
    or a process that never finished). Whether that confirms a failure is
    left to the analysis.
    """
    found = []
    for directory in sorted(receipts.glob("collected-ids-main-*")):
        group = int(directory.name.rsplit("-", 1)[1])
        retried = rows(directory / "terminal-retry.jsonl")
        again = None
        if retried is not None:
            again = {key: any(phase[1] == "failed" for phase in phases) for key, _label, phases in retried}
        for key, label, phases in rows(directory / "terminal.jsonl") or []:
            if not any(phase[1] == "failed" for phase in phases):
                continue
            retry = None
            if again is not None:
                retry = "missing" if key not in again else "failed" if again[key] else "passed"
            found.append({"group": group, "id": label, "file": test_file(label), "retry": retry})
    return found


def gh_api(endpoint, *flags):
    return subprocess.run(["gh", "api", *flags, endpoint], capture_output=True, check=True, timeout=120).stdout


def local_gh_api(endpoint):
    # Job logs hold terminal colour codes, which gh drops unless allowed.
    # The flag is for a local gh (2.105); the CI log job does not need it.
    return gh_api(endpoint, "--allow-escape-sequences")


def fetch_map(api, repository, tested, now, is_ancestor):
    """The newest dev push map that is an ancestor of the tested commit and fresh.

    Only an artifact of this repository's own Backend CI push run on dev: a
    pull request's run can upload an artifact of the same name.
    """
    root = f"repos/{repository}/actions"
    listing = json.loads(api(f"{root}/artifacts?name={MAP_ARTIFACT}&per_page=20"))["artifacts"]
    candidates = sorted(
        (a for a in listing if a["name"] == MAP_ARTIFACT and not a["expired"]),
        key=lambda a: (a["created_at"], a["id"]),
        reverse=True,
    )
    reasons = []
    for artifact in candidates[:MAP_CANDIDATES]:
        run_id = int(artifact["workflow_run"]["id"])
        run = json.loads(api(f"{root}/runs/{run_id}"))
        if not (
            run["event"] == "push"
            and run["head_branch"] == "dev"
            and run["path"].split("@", 1)[0] == ".github/workflows/backend-ci.yml"
            and (run.get("repository") or {}).get("full_name") == repository
            and (run.get("head_repository") or {}).get("full_name") == repository
        ):
            reasons.append(f"run {run_id} is not a Backend CI dev push")
            continue
        if artifact["size_in_bytes"] > MAP_MAX_BYTES:
            raise MapError(f"map of run {run_id} too large")
        raw = api(f"{root}/artifacts/{int(artifact['id'])}/zip")
        impact = Impact(verified_map(raw, artifact["digest"]))
        if impact.sha != run["head_sha"]:
            raise MapError(f"map of run {run_id} names another commit")
        built = datetime.datetime.fromisoformat(impact.built_at)
        if now - built > MAP_MAX_AGE:
            raise MapError(f"newest map ({impact.sha[:10]}, run {run_id}) is older than 24 h")
        if not is_ancestor(impact.sha, tested):
            reasons.append(f"map {impact.sha[:10]} is not an ancestor of the tested commit")
            continue
        return impact, run_id
    raise MapError("; ".join(reasons) or "no current map")


def verified_map(raw, digest):
    if digest != "sha256:" + hashlib.sha256(raw).hexdigest():
        raise MapError("map digest mismatch")
    with zipfile.ZipFile(io.BytesIO(raw)) as archive:
        if archive.namelist() != [MAP_MEMBER]:
            raise MapError(f"expected only {MAP_MEMBER} in the archive")
        member = archive.getinfo(MAP_MEMBER)
        if member.file_size > MAP_MAX_BYTES:
            raise MapError("map file too large")
        return json.loads(archive.read(member).decode("utf-8"))


def is_ancestor(ancestor, commit):
    return subprocess.call(["git", "merge-base", "--is-ancestor", ancestor, commit]) == 0


def log(scope, timings, receipts, context, *, api=gh_api, ancestor=is_ancestor, now=None):
    """The full record of one run: inputs, each arm, and what each would miss."""
    now = now or datetime.datetime.now(datetime.timezone.utc)
    main = main_inventory(receipts)
    seconds = file_seconds(timings, main)
    paths = changed_paths(scope)
    record = {
        "version": VERSION,
        "context": context,
        "scope": {key: scope.get(key) for key in ("diff_base", "diff_head", "policy_base", "tested_commit")},
        "paths": None if paths is None else sorted(paths),
        "seconds": {path: round(value, 3) for path, value in sorted(seconds.items())},
        "main_files": len(main),
        "failures": failures(receipts),
    }
    impact = None
    try:
        impact, run_id = fetch_map(api, context["repository"], scope["tested_commit"], now, ancestor)
        record["map"] = {"sha": impact.sha, "built_at": impact.built_at, "run": run_id}
    except Exception as exc:  # noqa: BLE001 - arms 1 and 2 then log a full run
        record["map"] = {"error": str(exc) if isinstance(exc, MapError) else type(exc).__name__}
    arms = []
    for arm in (0, 1, 2):
        if paths is None:
            arms.append(full_run(arm, "impact unknown", sum(seconds.values())))
            arms[-1]["would_skip_failures"] = []
            continue
        result = select(
            arm,
            paths,
            main,
            seconds,
            impact,
            on_base=lambda path: blob(scope["policy_base"], path) is not None,
            changed_declaration=lambda path: declaration_changed(
                blob(scope["diff_base"], path), blob(scope["diff_head"], path)
            ),
        )
        skipped = set(result["skipped"])
        result["would_skip_failures"] = [f for f in record["failures"] if f["file"] in skipped]
        arms.append(result)
    record["arms"] = arms
    return record


# --- Replay on past pull request runs --------------------------------------

ROLLUP_PREFIX = ci_scope.ROLLUP_PREFIX
# A run with shards takes 15 minutes or more; a draft's or a backend-free
# run's ends in under 10 (the heavy jobs skip).
SHARD_RUN_SECONDS = 600
# Main-suite legs only: Metrics keeps its all-or-none rule (design B4).
MAIN_SHARD = re.compile(r"(?:.* / )?pytest shard (\d+)")
LOG_TIMESTAMP = re.compile(r"^\d{4}-\d\d-\d\dT[0-9:.]+Z ")
# pytest -ra short summary: "FAILED path.py::id - message" (ERROR for setup
# and teardown errors, or "ERROR path.py - ..." for a collection error).
SUMMARY_LINE = re.compile(r"^(?:FAILED|ERROR) (\S+?\.py(?:::.*?)?)(?: - .*)?$")
BASE_RED_WINDOW = datetime.timedelta(hours=6)


def confirmed_failures(log_text):
    """The confirmed failing test ids in one shard job's log.

    The Run shard step re-runs 1 to 10 failed tests once, inside a
    "Retry of N failed test(s)" group: then only what failed again counts.
    With more than 10 failures there is no re-run, and the first pass counts.
    A process the hang watchdog ended prints no summary and yields nothing.
    """
    first, again, in_retry, retried = set(), set(), False, False
    for raw in log_text.splitlines():
        line = LOG_TIMESTAMP.sub("", raw, count=1)
        if line.startswith("##[group]Retry of "):
            in_retry = retried = True
        elif in_retry and line.startswith("##[endgroup]"):
            in_retry = False
        elif found := SUMMARY_LINE.match(line):
            (again if in_retry else first).add(found[1])
    return sorted(again if retried else first)


def when(stamp):
    return datetime.datetime.fromisoformat(stamp.replace("Z", "+00:00"))


def base_red(runs, window=BASE_RED_WINDOW):
    """Test ids that are not the pull request's fault.

    A test that failed on two pull requests within the window whose changed
    paths share nothing is red on the base or flaky (design 5.2).
    """
    by_test = {}
    for run in runs:
        for test in run["failing"]:
            by_test.setdefault(test, []).append(run)
    red = set()
    for test, found in by_test.items():
        for number, one in enumerate(found):
            if any(
                one["pr"] != other["pr"]
                and abs(when(one["created_at"]) - when(other["created_at"])) <= window
                and not set(one["paths"]) & set(other["paths"])
                for other in found[number + 1 :]
            ):
                red.add(test)
                break
    return red


class BudgetSpent(RuntimeError):
    pass


class Budget:
    """Counts REST calls, retries a failed one once, and refuses one past the cap.

    With a cache directory, a response read before is served from it and
    costs no call: a replay that stopped, or a later one with a map, reads
    the same runs again for free.
    """

    def __init__(self, api, cap, cache=None):
        self.api, self.cap, self.calls, self.cache = api, cap, 0, cache

    def left(self):
        return self.cap - self.calls

    def __call__(self, endpoint):
        saved = None
        if self.cache:
            saved = Path(self.cache) / hashlib.sha256(endpoint.encode()).hexdigest()
            if saved.is_file():
                return saved.read_bytes()
        for attempt in (1, 2):
            if self.calls >= self.cap:
                raise BudgetSpent("REST budget spent")
            self.calls += 1
            try:
                found = self.api(endpoint)
                break
            except subprocess.CalledProcessError:
                if attempt == 2:
                    raise
        if saved:
            saved.parent.mkdir(parents=True, exist_ok=True)
            saved.write_bytes(found)
        return found


def candidate_runs(api, repository, since, until):
    """Failed Backend CI pull request runs into dev from this repository that ran shards."""
    root = f"repos/{repository}/actions/workflows/backend-ci.yml/runs"
    found = []
    day = since.date()
    while day <= until.date():
        page = 1
        while True:
            listing = json.loads(
                api(f"{root}?event=pull_request&status=failure&created={day.isoformat()}&per_page=100&page={page}")
            )["workflow_runs"]
            for run in listing:
                into_dev = [pr for pr in run.get("pull_requests") or [] if pr["base"]["ref"] == "dev"]
                if (
                    into_dev
                    and since <= when(run["created_at"]) <= until
                    and (run.get("head_repository") or {}).get("full_name") == repository
                    and not run["head_branch"].startswith(ROLLUP_PREFIX)
                    and (when(run["updated_at"]) - when(run["run_started_at"])).total_seconds() >= SHARD_RUN_SECONDS
                ):
                    found.append(run | {"pr": into_dev[0]["number"], "base_sha": into_dev[0]["base"]["sha"]})
            if len(listing) < 100:
                break
            page += 1
        day += datetime.timedelta(days=1)
    return sorted(found, key=lambda run: run["id"])


def replay_run(api, repository, run):
    """One run's confirmed main-suite failures and changed paths, or a reason to drop it."""
    root = f"repos/{repository}"
    jobs = json.loads(api(f"{root}/actions/runs/{run['id']}/jobs?filter=latest&per_page=100"))["jobs"]
    failed = [job for job in jobs if job["conclusion"] == "failure" and MAIN_SHARD.fullmatch(job["name"])]
    if not failed:
        return {"dropped": "no failed main shard"}
    if api.left() < len(failed) + 1:
        return None
    failing = set()
    for job in failed:
        failing.update(confirmed_failures(api(f"{root}/actions/jobs/{job['id']}/logs").decode("utf-8", "replace")))
    if not failing:
        return {"dropped": "failed main shards without a confirmed test failure"}
    compare = json.loads(api(f"{root}/compare/{run['base_sha']}...{run['head_sha']}"))
    files = compare.get("files") or []
    # The compare API lists at most 300 files: more is an unknown diff.
    if len(files) >= 300:
        return {"dropped": "300 or more changed files"}
    added = {f["filename"] for f in files if f["status"] == "added"}
    paths = {f["filename"] for f in files} | {f["previous_filename"] for f in files if f.get("previous_filename")}
    return {
        "run": run["id"],
        "pr": run["pr"],
        "created_at": run["created_at"],
        "base_sha": compare.get("merge_base_commit", {}).get("sha", run["base_sha"]),
        "head_sha": run["head_sha"],
        "paths": sorted(paths),
        "added": sorted(added),
        "failing": sorted(failing),
    }


def fetched_blob(revision, path, fetched=set()):  # noqa: B006 - one cache per process
    """blob(), fetching the commit once when this clone lacks it (arm 2 only)."""
    found = blob(revision, path)
    if found is None and revision not in fetched:
        fetched.add(revision)
        subprocess.run(["git", "fetch", "-q", "--no-tags", "--depth=1", "origin", revision], capture_output=True)
        found = blob(revision, path)
    return found


def backtest(api, repository, since, until, main, seconds, impact=None, *, budget=800, seed=0, read_blob=None, cache=None):
    """Replay the arms on past pull request runs with confirmed test failures.

    The runs are taken in a seeded random order until the REST budget is
    spent, so a cut-short replay is a uniform sample. The arms use today's
    inventory and timings (and the given map), not each run's own.
    """
    read_blob = read_blob or fetched_blob
    api = Budget(api, budget, cache)
    candidates = candidate_runs(api, repository, since, until)
    order = list(candidates)
    random.Random(seed).shuffle(order)
    replayed, dropped = [], {}
    for run in order:
        if api.left() < 3:
            break
        try:
            result = replay_run(api, repository, run)
        except BudgetSpent:
            break
        except (subprocess.CalledProcessError, subprocess.TimeoutExpired, ValueError, KeyError):
            result = {"dropped": "API error"}
        if result is None:
            break
        if "dropped" in result:
            dropped[result["dropped"]] = dropped.get(result["dropped"], 0) + 1
        else:
            replayed.append(result)
    red = base_red(replayed)
    qualifying = []
    for run in replayed:
        failing = [test for test in run["failing"] if test not in red]
        if failing:
            qualifying.append(run | {"failing": failing, "files": sorted({test_file(t) for t in failing})})
    arms = [0] if impact is None else [0, 1, 2]
    for run in qualifying:
        run["arms"] = []
        for arm in arms:
            result = select(
                arm,
                set(run["paths"]),
                main,
                seconds,
                impact,
                on_base=lambda path, run=run: path not in run["added"],
                changed_declaration=lambda path, run=run: declaration_changed(
                    read_blob(run["base_sha"], path), read_blob(run["head_sha"], path)
                ),
            )
            skipped = set(result["skipped"])
            run["arms"].append(
                {
                    "arm": arm,
                    "full": result["full"],
                    "selected_seconds": result["selected_seconds"],
                    "escape": all(path in skipped for path in run["files"]),
                    "skipped_failing": sorted(set(run["files"]) & skipped),
                }
            )
    return {
        "since": since.isoformat(),
        "until": until.isoformat(),
        "candidates": len(candidates),
        "replayed": len(replayed),
        "dropped": dropped,
        "base_red_tests": sorted(red),
        "qualifying": qualifying,
        "main_seconds": round(sum(seconds.get(path, 0.0) for path in main), 1),
        "rest_calls": api.calls,
        "budget": budget,
        "seed": seed,
        "arms": [backtest_row(arm, qualifying) for arm in arms],
    }


def backtest_row(arm, runs):
    rows = [next(r for r in run["arms"] if r["arm"] == arm) for run in runs]
    minutes = sorted(r["selected_seconds"] / 60 for r in rows)
    escapes = sum(r["escape"] for r in rows)
    return {
        "arm": arm,
        "n": len(rows),
        "escapes": escapes,
        "escape_rate": round(escapes / len(rows), 4) if rows else None,
        "full_runs": sum(r["full"] is not None for r in rows),
        "mean_test_min": round(sum(minutes) / len(minutes), 1) if minutes else None,
        "median_test_min": round(minutes[len(minutes) // 2], 1) if minutes else None,
    }


def backtest_table(record):
    lines = [
        f"Window {record['since']} to {record['until']}: {record['candidates']} failed runs with shards, "
        f"{record['replayed']} replayed with a confirmed main-suite failure, "
        f"{len(record['qualifying'])} qualifying after the base-red filter "
        f"({len(record['base_red_tests'])} tests dropped). REST calls: {record['rest_calls']} of {record['budget']}. "
        f"Main suite: {record['main_seconds'] / 60:.0f} test-min.",
        "",
        "| Arm | n | Escapes | Escape rate | Full runs | Mean test-min | Median test-min |",
        "|---|---|---|---|---|---|---|",
    ]
    for row in record["arms"]:
        rate = "n/a" if row["escape_rate"] is None else f"{row['escape_rate']:.1%}"
        lines.append(
            f"| {row['arm']} | {row['n']} | {row['escapes']} | {rate} | {row['full_runs']} "
            f"| {row['mean_test_min']} | {row['median_test_min']} |"
        )
    return "\n".join(lines) + "\n"


def newest_artifact(api, repository, name, member, *, branch=None):
    """One file from the newest unexpired artifact of that name."""
    root = f"repos/{repository}/actions"
    listing = json.loads(api(f"{root}/artifacts?name={name}&per_page=10"))["artifacts"]
    for artifact in sorted(listing, key=lambda a: a["created_at"], reverse=True):
        if artifact["expired"] or (branch and artifact["workflow_run"].get("head_branch") != branch):
            continue
        raw = api(f"{root}/artifacts/{int(artifact['id'])}/zip")
        if artifact["digest"] != "sha256:" + hashlib.sha256(raw).hexdigest():
            raise MapError(f"{name}: digest mismatch")
        with zipfile.ZipFile(io.BytesIO(raw)) as archive:
            return archive.read(member)
    raise MapError(f"no current {name}")


def backtest_main(args):
    repository = args.repository
    api = Budget(local_gh_api, args.budget, args.cache)
    if args.inventory:
        inventory = json.loads(args.inventory.read_text(encoding="utf-8"))
    else:
        inventory = json.loads(newest_artifact(api, repository, "collected-ids-main-1", "eligible.json"))
    if args.timings:
        timings = json.loads(args.timings.read_text(encoding="utf-8"))
    else:
        timings = json.loads(newest_artifact(api, repository, "test-durations-saved", ".test_durations", branch="dev"))
    main = {test_file(label) for _key, label, _expected in inventory}
    impact = Impact(json.loads(args.map.read_text(encoding="utf-8"))) if args.map else None
    until = args.until or datetime.datetime.now(datetime.timezone.utc)
    record = backtest(
        local_gh_api, repository, args.since, until, main, file_seconds(timings, main), impact,
        budget=args.budget - api.calls, seed=args.seed, cache=args.cache,
    )
    record["rest_calls"] += api.calls
    record["budget"] = args.budget
    args.out.write_text(json.dumps(record, indent=1, sort_keys=True), encoding="utf-8")
    sys.stdout.write(backtest_table(record))
    return 0


def summary(record):
    lines = [
        "### Impact log (log mode: every test ran)",
        "",
        f"Map: {record['map'].get('sha', '')[:10] or record['map'].get('error')}. "
        f"First-pass failures in the main suite: {len(record['failures'])}.",
        "",
        "| Arm | Plan | Test-min | Skipped files | Failing tests it skips (failed again on retry) |",
        "|---|---|---|---|---|",
    ]
    for arm in record["arms"]:
        missed = arm.get("would_skip_failures", [])
        again = sum(f["retry"] in ("failed", None) for f in missed)
        plan = f"full: {arm['full']}" if arm["full"] else "selected"
        lines.append(
            f"| {arm['arm']} | {plan} | {arm['selected_seconds'] / 60:.1f} of {arm['main_seconds'] / 60:.1f}"
            f" | {len(arm['skipped'])} | {len(missed)} ({again}) |"
        )
    return "\n".join(lines) + "\n"


def instant(text):
    value = datetime.datetime.fromisoformat(text)
    return value if value.tzinfo else value.replace(tzinfo=datetime.timezone.utc)


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__.split("\n", 1)[0])
    commands = parser.add_subparsers(dest="command", required=True)
    run_log = commands.add_parser("log", help="this run's record (the impact-log job)")
    run_log.add_argument("--timings", type=Path, required=True)
    run_log.add_argument("--receipts", type=Path, required=True)
    run_log.add_argument("--out", type=Path, required=True)
    replay = commands.add_parser("backtest", help="replay the arms on past pull request runs")
    replay.add_argument("--since", type=instant, required=True, help="ISO time, UTC if no zone")
    replay.add_argument("--until", type=instant)
    replay.add_argument("--map", type=Path, help="a test-impact-map impact-map.json: adds arms 1 and 2")
    replay.add_argument("--inventory", type=Path, help="eligible.json; default: the newest collected-ids-main-1")
    replay.add_argument("--timings", type=Path, help="default: the newest dev test-durations-saved")
    replay.add_argument("--budget", type=int, default=800, help="REST calls at most")
    replay.add_argument("--seed", type=int, default=0)
    replay.add_argument("--cache", type=Path, help="keep responses here; a cached one costs no call")
    replay.add_argument("--repository", default="future-agi/future-agi")
    replay.add_argument("--out", type=Path, required=True)
    args = parser.parse_args(argv)
    if args.command == "backtest":
        return backtest_main(args)
    # Log mode: no outcome here may change a check, so every error is a warning.
    try:
        context = {
            "repository": os.environ["GITHUB_REPOSITORY"],
            "run": os.environ.get("GITHUB_RUN_ID"),
            "attempt": os.environ.get("GITHUB_RUN_ATTEMPT"),
            "pull_request": os.environ.get("PR_NUMBER"),
            "head_ref": os.environ.get("HEAD_REF"),
            "ci_full_label": os.environ.get("CI_FULL_LABEL"),
            "full_on_pull_requests": os.environ.get("BACKEND_FULL_ON_PULL_REQUESTS"),
        }
        with open(args.timings, encoding="utf-8") as handle:
            timings = json.load(handle)
        record = log(json.loads(os.environ["SCOPE"]), timings, args.receipts, context)
        args.out.parent.mkdir(parents=True, exist_ok=True)
        args.out.write_text(json.dumps(record, sort_keys=True), encoding="utf-8")
        text = summary(record)
        sys.stdout.write(text)
        for arm in record["arms"]:
            sys.stdout.write(f"::group::Arm {arm['arm']} skip list ({len(arm['skipped'])} files)\n")
            sys.stdout.write("".join(f"{path}\n" for path in arm["skipped"]))
            sys.stdout.write("::endgroup::\n")
        if path := os.environ.get("GITHUB_STEP_SUMMARY"):
            with open(path, "a", encoding="utf-8") as handle:
                handle.write(text)
    except Exception as exc:  # noqa: BLE001 - log mode never fails the run
        sys.stdout.write(f"::warning title=Impact log::no record: {type(exc).__name__}: {exc}\n")
    return 0


if __name__ == "__main__":
    sys.exit(main())
