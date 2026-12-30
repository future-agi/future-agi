"""Tests for gce_route.py: routing, relay, capacity, pickup, watchdog, results,
the REST call budget, spot preemption and its ledger, and the named races.

Every payload here is CONSTRUCTED in the shape of the REST API's runs, jobs
and artifacts listings (trimmed to the fields the script reads): no GCE shard
run exists until the pool is adopted. Replace them with recorded payloads
from the first canary group; in particular the shape of a job whose runner
was lost (runner_lost) must be confirmed there. No network: the API and the
clock are fakes. The gate tests run jq on Backend Tests Pass's own script.
"""

import copy
import email.message
import importlib.util
import io
import json
import pathlib
import re
import subprocess
import sys
import tempfile
import unittest
import urllib.error
import zipfile
from unittest import mock
from datetime import datetime, timedelta, timezone

SCRIPTS = pathlib.Path(__file__).resolve().parent
sys.path.insert(0, str(SCRIPTS))

import gce_route as route  # noqa: E402

REPO = "future-agi/future-agi"
SHA = "a" * 40
PARENT, GCE = 100, 200
BRANCH = "gh-readonly-queue/dev/pr-7-" + "b" * 40
TITLE = f"Backend GCE shards for run {PARENT} attempt 1"
START = datetime(2026, 12, 5, 10, 0, tzinfo=timezone.utc)
LEGS = [
    {"suite": "main", "name": "pytest", "markers": "not metrics and not agentic_eval", "timeout": 45, "splits": 2, "group": n}
    for n in (1, 2)
] + [{"suite": "agentic_eval", "name": "agentic eval", "markers": "agentic_eval", "timeout": 30, "splits": 1, "group": 1}]
SHARDS = json.dumps({"include": LEGS}, separators=(",", ":"))
NAMES = ["backend / pytest shard 1", "backend / pytest shard 2", "backend / agentic eval shard 1"]
KEYS = ["main/1", "main/2", "agentic_eval/1"]


def iso(at):
    return at.strftime("%Y-%m-%dT%H:%M:%SZ")


def gce_run(status="in_progress", conclusion=None, title=TITLE, run_id=GCE):
    # GitHub's shape: a run with a run-name lists it as "name" too, not the
    # workflow's name (read back from run 48050656168).
    return {
        "id": run_id,
        "name": title,
        "path": ".github/workflows/backend-queue-gce.yml",
        "display_title": title,
        "run_attempt": 1,
        "status": status,
        "conclusion": conclusion,
    }


def job(name, status="queued", runner="", conclusion=None, created=START, steps=None):
    found = {
        "name": name,
        "status": status,
        "runner_name": runner,
        "conclusion": conclusion,
        "created_at": iso(created),
    }
    if steps is not None:
        found["steps"] = steps
    return found


def running(name, runner="fagi-11-81"):
    return job(name, "in_progress", runner)


def step(name, status="completed", conclusion="success"):
    return {"name": name, "status": status, "conclusion": conclusion}


def passed(name, runner="fagi-11-81"):
    return job(name, "completed", runner, "success", steps=[step("Set up job"), step("Run shard")])


def lost(name, runner="fagi-11-82"):
    """A shard whose spot VM was preempted mid-shard: GitHub failed the job
    once its runner was lost, with "Run shard" still unfinished and no step
    failed (CONSTRUCTED; confirm against a recorded payload)."""
    return job(name, "completed", runner, "failure", steps=[
        step("Set up job"), step("Migrate the test database from zero"),
        step("Run shard", "in_progress", None), step("Upload JUnit results", "queued", None)])


def failed(name, at="Run shard", runner="fagi-11-82"):
    """A shard that failed on the pool: its tests failed ("Run shard") or an
    earlier step errored; the steps after it were skipped."""
    order = ["Set up job", "Migrate the test database from zero", "Run shard", "Upload JUnit results"]
    steps, seen = [], False
    for name_ in order:
        if name_ == at:
            steps.append(step(name_, "completed", "failure"))
            seen = True
        else:
            steps.append(step(name_, "completed", "skipped" if seen else "success"))
    return job(name, "completed", runner, "failure", steps=steps)


def merged(status="completed", conclusion="success"):
    """The GCE run's merge job (gce_route.MERGE_JOB), after the shards."""
    return job(route.MERGE_JOB, status, "GitHub Actions 7" if status != "queued" else "", conclusion)


def watchdog(status="completed", conclusion="success", marker="success"):
    """The parent's "backend / GCE shards" job as the jobs listing shows it,
    with its steps: the marker step succeeds only when it chose the pool."""
    steps = [{"name": "Decide where the shards run (any doubt runs them hosted)", "conclusion": conclusion}]
    if marker is not None:
        steps.append({"name": route.MARKER_STEP, "conclusion": marker})
    return {"name": "backend / GCE shards", "status": status,
            "conclusion": conclusion if status == "completed" else None, "steps": steps}


class Clock:
    def __init__(self):
        self.at = START

    def now(self):
        return self.at

    def sleep(self, seconds):
        self.at += timedelta(seconds=seconds)


class FakeApi:
    """Answers by path, with its query first, else without. A callable answer
    gets the clock. Counts like gce_route.Api: every call, except a GET whose
    answer is unchanged since the last read of the same path (a 304 to its
    ETag), and refuses calls past `cap` (BudgetSpent), a GET already when only
    `reserve` calls are left."""

    def __init__(self, clock, cap=None):
        self.clock, self.answers, self.gets, self.posts, self.downloads = clock, {}, [], [], []
        self.post_status = 204
        self.cap, self.reserve, self.counted, self.conditional, self.seen = cap, 0, 0, 0, {}

    def charge(self, what, method="GET"):
        if self.cap is not None and self.counted >= self.cap - (self.reserve if method == "GET" else 0):
            raise route.BudgetSpent(f"{what}: this job's REST call budget of {self.cap} is spent")

    def answer(self, path):
        answer = self.answers[path] if path in self.answers else self.answers[path.split("?")[0]]
        if callable(answer):
            answer = answer(self.clock.at)
        return answer

    def get(self, path):
        self.charge(path)
        self.gets.append(path)
        answer = self.answer(path)
        if isinstance(answer, Exception):
            self.counted += 1
            raise answer
        if path in self.seen and self.seen[path] == answer:
            self.conditional += 1
        else:
            self.counted += 1
            self.seen[path] = copy.deepcopy(answer)
        return copy.deepcopy(answer)

    def post(self, path, body=None):
        self.charge(path, "POST")
        self.counted += 1
        self.posts.append((path, body))
        if isinstance(self.post_status, Exception):
            raise self.post_status
        return self.post_status

    def download(self, path):
        self.charge(path)
        self.counted += 1
        self.downloads.append(path)
        answer = self.answer(path)
        if isinstance(answer, Exception):
            raise answer
        return answer


RUNS = f"/repos/{REPO}/actions/workflows/backend-queue-gce.yml/runs"
GCE_RUN = f"/repos/{REPO}/actions/runs/{GCE}"
GCE_JOBS = f"/repos/{REPO}/actions/runs/{GCE}/jobs"
PARENT_RUN = f"/repos/{REPO}/actions/runs/{PARENT}"
PARENT_JOBS = f"/repos/{REPO}/actions/runs/{PARENT}/attempts/1/jobs"
DISPATCH = f"/repos/{REPO}/actions/workflows/backend-queue-gce.yml/dispatches"
CANCEL = f"/repos/{REPO}/actions/runs/{GCE}/cancel"
RATE_LIMIT = "/rate_limit"
ARTIFACTS = f"/repos/{REPO}/actions/artifacts"
LONGEST = {loop: timedelta(seconds=schedule[2]) for loop, schedule in route.SCHEDULES.items()}


def silent(*_):
    pass


def ledger_zip(groups):
    raw = io.BytesIO()
    with zipfile.ZipFile(raw, "w") as archive:
        archive.writestr(route.LEDGER_FILE, json.dumps({"schema": 1, "groups": groups}))
    return raw.getvalue()


def ledger_artifact(artifact_id, created, branch=BRANCH, head_repository_id=1):
    return {"id": artifact_id, "name": route.LEDGER_NAME, "expired": False, "created_at": iso(created),
            "workflow_run": {"id": 900 + artifact_id, "repository_id": 1, "head_repository_id": head_repository_id,
                             "head_branch": branch, "head_sha": SHA}}


def record(at, routed=42, preempted=0, **extra):
    return {"at": iso(at), "routed": routed, "preempted": preempted, **extra}


# The fork check (gce_route.fork_check): what has landed on dev, and the
# comparison of dev with the merge group's head (SHA), CONSTRUCTED in the
# shape of the REST compare and pull request answers (trimmed to the fields
# the script reads); confirm against recorded payloads in the canary.
LANDED = "c" * 40
COMPARE = f"/repos/{REPO}/compare/dev...{SHA}"
FORK = "someone/future-agi"


def pull_path(number):
    return f"/repos/{REPO}/pulls/{number}"


def merge_commit(sha, below, member, number):
    """A merge-queue merge commit (merge method MERGE): the chain below it
    first, the member's head second."""
    return {"sha": sha, "parents": [{"sha": below}, {"sha": member}],
            "commit": {"message": f"Merge pull request #{number} from future-agi/branch-{number}\n\nA title"}}


def pull(number, head, source=REPO, base="dev"):
    """A pull request; `source` None is a deleted fork (head.repo null)."""
    return {"number": number, "state": "open",
            "head": {"sha": head, "repo": None if source is None else {"full_name": source}},
            "base": {"ref": base, "repo": {"full_name": REPO}}}


def queue_chain(prs, landed=LANDED, head=SHA):
    """(comparison, {path: pull request}, base_sha) of a merge group whose
    chain from what has landed on dev holds one merge commit per (number,
    source) in `prs`, oldest first, the newest being `head`. base_sha is the
    newest merge commit's first parent: under HEADGREEN the entry ahead in
    the queue (or what has landed, for the first entry)."""
    commits, pulls, below, base = [], {}, landed, landed
    for n, (number, source) in enumerate(prs):
        member = f"{number:040x}"
        sha = head if n == len(prs) - 1 else f"{0xe000 + n:040x}"
        commits += [{"sha": member, "parents": [{"sha": landed}], "commit": {"message": "fix: a change"}},
                    merge_commit(sha, below, member, number)]
        pulls[pull_path(number)] = pull(number, member, source)
        base, below = below, sha
    return {"merge_base_commit": {"sha": landed}, "total_commits": len(commits), "commits": commits}, pulls, base


class Case(unittest.TestCase):
    def setUp(self):
        self.clock = Clock()
        self.api = FakeApi(self.clock)
        self.said = []

    def say(self, line):
        self.said.append(line)


class BasicsTest(Case):
    def test_title_and_planned_check_names(self):
        self.assertEqual(route.title(PARENT, 1), TITLE)
        self.assertEqual(route.planned(SHARDS), dict(zip(NAMES, KEYS)))
        self.assertEqual(route.plan_legs(SHARDS), dict(zip(KEYS, LEGS)))
        for bad in ('{"include": []}', '{"include": [{"suite": "main", "name": "pytest", "group": "1"}]}',
                    json.dumps({"include": LEGS + LEGS[:1]}), "[]", ""):
            with self.subTest(shards=bad), self.assertRaises((ValueError, KeyError, TypeError)):
                route.planned(bad)

    def test_pickup_timeout_defaults_to_ten_and_is_capped(self):
        # Capped at the longest timeout whose reads fit the call caps (13).
        for value, minutes in ((None, 10), ("", 10), ("3", 3), ("13", 13), ("14", 13), ("30", 13), ("99", 13),
                               ("100", 10), ("0", 10), ("x", 10), (" 7 ", 7), ("-5", 10)):
            with self.subTest(value=value):
                self.assertEqual(route.pickup_minutes(value), minutes)

    def test_max_concurrent_is_one_to_three_hundred(self):
        for value, expected in (("42", 42), (" 84 ", 84), ("300", 300), ("1", 1), ("301", None), ("0", None),
                                ("", None), (None, None), ("x", None), ("-1", None), ("2.5", None), ("042", None)):
            with self.subTest(value=value):
                self.assertEqual(route.max_concurrent(value), expected)

    def test_the_preemption_kill_threshold_defaults_to_ten_percent(self):
        for value, expected in ((None, 10), ("", 10), ("0", 0), ("5", 5), (" 25 ", 25), ("100", 100),
                                ("101", 10), ("-1", 10), ("2.5", 10), ("05", 10), ("x", 10)):
            with self.subTest(value=value):
                self.assertEqual(route.kill_pct(value), expected)

    def test_the_smallest_group_is_backend_cis_shard_count(self):
        # Every merge group with backend changes plans exactly SPLITS +
        # METRICS_SPLITS + AGENTIC_EVAL_SPLITS legs; route uses that sum.
        text = (SCRIPTS.parent / "workflows/backend-ci.yml").read_text()
        counts = [int(re.search(rf'(?m)^  {name}: "([0-9]+)"$', text)[1])
                  for name in ("SPLITS", "METRICS_SPLITS", "AGENTIC_EVAL_SPLITS")]
        self.assertEqual(route.MIN_GROUP_SHARDS, sum(counts))

    def test_the_marker_step_is_the_watchdogs_and_runs_only_for_the_pool(self):
        # pickup, devflow_tick.py and devflow_train.py read the verdict from
        # this step's conclusion: its name and condition must not drift.
        text = (SCRIPTS.parent / "workflows/backend-ci.yml").read_text()
        gce = text.split("\n  gce:\n", 1)[1].split("\n  gce-result:\n", 1)[0]
        self.assertIn(f"      - name: {route.MARKER_STEP}\n        if: steps.watch.outputs.leg == 'gce'\n", gce)
        self.assertEqual(text.count(route.MARKER_STEP), 1)

    def test_the_trusted_shard_workflow_pin_is_trusted_shards_sha(self):
        # backend-queue-gce.yml calls backend-shards.yml at the full
        # merge-commit SHA that the runner group's selected workflow names
        # (TRUSTED_SHARDS_SHA). A placeholder pin fails this test, so a change
        # cannot merge without a real, reviewed merge-commit SHA in both places.
        text = (SCRIPTS.parent / "workflows/backend-queue-gce.yml").read_text()
        refs = re.findall(r"(?m)^ +uses: future-agi/ci-runner-workflows/\.github/workflows/backend-shards\.yml@(\S+)"
                          r"(?: #[^\n]*)?$", text)
        self.assertEqual(len(refs), 1, refs)
        self.assertRegex(refs[0], r"\A[0-9a-f]{40}\Z", "fill in the trusted workflow's merge-commit SHA")
        self.assertEqual(refs[0], route.TRUSTED_SHARDS_SHA)

    def test_watchdog_leg_reads_the_marker_step(self):
        self.assertEqual(route.watchdog_leg([watchdog()]), "gce")
        for jobs, leg in (
            ([], None),
            ([job("backend / plan", "completed", "gh", "success")], None),
            ([watchdog("in_progress")], None),
            ([watchdog("queued", marker=None)], None),
            ([watchdog(marker="skipped")], "hosted"),
            ([watchdog(marker=None)], "hosted"),
            ([watchdog("completed", "failure", "skipped")], "hosted"),
            ([watchdog("completed", "cancelled", "success")], "hosted"),
            ([watchdog(), watchdog()], "hosted"),
            ([{**watchdog(), "steps": None}], "hosted"),
            ([{**watchdog(), "steps": watchdog()["steps"] * 2}], "hosted"),
        ):
            with self.subTest(jobs=jobs):
                self.assertEqual(route.watchdog_leg(jobs), leg)

    def test_a_rate_limit_is_told_apart(self):
        clock = lambda: 1000  # noqa: E731
        self.assertEqual(route.rate_limit_wait(429, {"Retry-After": "60"}, clock), 60)
        self.assertEqual(route.rate_limit_wait(403, {"X-RateLimit-Remaining": "0", "X-RateLimit-Reset": "1300"}, clock),
                         300)
        self.assertEqual(route.rate_limit_wait(403, {"X-RateLimit-Remaining": "0", "X-RateLimit-Reset": "900"}, clock), 0)
        for status, headers in ((403, {}), (403, {"X-RateLimit-Remaining": "12", "X-RateLimit-Reset": "1300"}),
                                (404, {"Retry-After": "60"}), (500, {"Retry-After": "60"}), (403, None),
                                (429, {"Retry-After": "soon"})):
            with self.subTest(status=status, headers=headers):
                self.assertIsNone(route.rate_limit_wait(status, headers, clock))
        limited = route.RateLimited("GET /x: rate-limited (HTTP 403)", 900)
        self.assertIsInstance(limited, route.Stopped)
        self.assertIsInstance(route.BudgetSpent("x"), route.Stopped)
        self.assertIsInstance(route.Stopped("x"), route.ApiError)

    def test_picked_up_needs_a_runner_and_no_skip_or_cancel(self):
        self.assertTrue(route.picked_up(running(NAMES[0])))
        self.assertTrue(route.picked_up(job(NAMES[0], "completed", "fagi-11-81", "failure")))
        for unpicked in (
            job(NAMES[0]),
            job(NAMES[0], "in_progress", ""),
            job(NAMES[0], "completed", "", "skipped"),
            job(NAMES[0], "completed", "fagi-11-81", "cancelled"),
            job(NAMES[0], "waiting"),
        ):
            with self.subTest(job=unpicked):
                self.assertFalse(route.picked_up(unpicked))

    def test_poll_offsets_back_off_and_stay_in_their_window(self):
        self.assertEqual(route.poll_offsets(1800, 60, 60, 480), [60, 120, 240, 480, 960, 1440])
        self.assertEqual(route.poll_offsets(1500, 0, 30, 480), [0, 30, 90, 210, 450, 930, 1410])
        self.assertEqual(route.poll_offsets(3600, 120, 120, 600, last=True),
                         [120, 240, 480, 960, 1560, 2160, 2760, 3360, 3600])
        self.assertEqual(route.poll_offsets(100, 300, 300, 600, last=True), [100])
        self.assertEqual(route.poll_offsets(100, 300, 300, 600), [])


class _Response:
    def __init__(self, status=200, body=b"{}", headers=None):
        self.status, self.body, self.headers = status, body, headers or {}

    def __enter__(self):
        return self

    def __exit__(self, *_):
        return False

    def read(self, size=-1):
        return self.body if size < 0 else self.body[:size]


class _Opener:
    def __init__(self, *answers):
        self.answers, self.requests = list(answers), []

    def open(self, request, timeout=None):
        self.requests.append(request)
        answer = self.answers.pop(0)
        if isinstance(answer, Exception):
            raise answer
        return answer


def http_error(code, headers=None):
    message = email.message.Message()
    for key, value in (headers or {}).items():
        message[key] = value
    return urllib.error.HTTPError("https://api.github.com/x", code, "", message, io.BytesIO(b""))


class ApiTest(unittest.TestCase):
    """gce_route.Api itself, on a fake opener: the counter, conditional
    requests, the stop on 403/429 and the cap."""

    def test_a_304_reuses_the_last_copy_and_is_not_counted(self):
        api = route.Api("token", cap=5)
        api.opener = _Opener(_Response(200, b'{"jobs": []}', {"ETag": 'W/"1"'}), http_error(304))
        self.assertEqual(api.get("/repos/x/actions/runs/1/jobs"), {"jobs": []})
        self.assertEqual(api.get("/repos/x/actions/runs/1/jobs"), {"jobs": []})
        self.assertEqual((api.counted, api.conditional), (1, 1))
        first, second = api.opener.requests
        self.assertIsNone(first.get_header("If-none-match"))
        self.assertEqual(second.get_header("If-none-match"), 'W/"1"')

    def test_any_403_or_429_stops_and_is_counted(self):
        for error, kind, wait in (
            (http_error(403, {"X-RateLimit-Remaining": "0", "X-RateLimit-Reset": "99999999999"}), route.RateLimited,
             True),
            (http_error(429, {"Retry-After": "60"}), route.RateLimited, 60),
            (http_error(403), route.Stopped, None),
            (http_error(429), route.Stopped, None),
        ):
            api = route.Api("token")
            api.opener = _Opener(error)
            with self.subTest(code=error.code, headers=dict(error.headers)), self.assertRaises(kind) as raised:
                api.get("/repos/x/actions/runs?status=queued")
            self.assertEqual(api.counted, 1)
            if wait is None:
                self.assertNotIsInstance(raised.exception, route.RateLimited)
            elif wait is not True:
                self.assertEqual(raised.exception.wait, wait)
            self.assertNotIn("status=queued", str(raised.exception))

    def test_other_errors_answer_their_status_and_count(self):
        api = route.Api("token")
        api.opener = _Opener(http_error(404), OSError("reset"))
        self.assertEqual(api.post("/repos/x/actions/runs/1/cancel"), 404)
        with self.assertRaises(route.ApiError):
            api.get("/repos/x/actions/runs/1")
        self.assertEqual(api.counted, 2)

    def test_a_call_past_the_cap_is_never_sent(self):
        api = route.Api("token", cap=1)
        api.opener = _Opener(_Response(200, b"{}"))
        api.get("/rate_limit")
        with self.assertRaises(route.BudgetSpent):
            api.get("/rate_limit")
        self.assertEqual((len(api.opener.requests), api.counted), (1, 1))
        self.assertTrue(route.spent(api))

    def test_a_get_never_spends_the_calls_kept_for_a_write(self):
        # Pickup keeps CANCEL_TRIES calls for its cancel: its reads stop first.
        api = route.Api("token", cap=3)
        api.reserve = 2
        api.opener = _Opener(_Response(200, b"{}"), _Response(202, b""), _Response(202, b""))
        api.get("/repos/x/actions/runs/1/jobs")
        with self.assertRaises(route.BudgetSpent):
            api.get("/repos/x/actions/runs/1/jobs?page=2")
        self.assertEqual(api.post("/repos/x/actions/runs/2/cancel"), 202)
        self.assertEqual(api.post("/repos/x/actions/runs/2/cancel"), 202)
        with self.assertRaises(route.BudgetSpent):
            api.post("/repos/x/actions/runs/2/cancel")
        self.assertEqual((len(api.opener.requests), api.counted), (3, 3))

    def test_an_archive_is_one_counted_call_and_fetched_without_the_token(self):
        api = route.Api("token", cap=3)
        api.opener = _Opener(http_error(302, {"Location": "https://storage.example/archive"}))
        api.plain = _Opener(_Response(200, b"zip-bytes"))
        self.assertEqual(api.download("/repos/x/actions/artifacts/7/zip"), b"zip-bytes")
        self.assertEqual(api.counted, 1)
        self.assertEqual(api.opener.requests[0].get_header("Authorization"), "Bearer token")
        self.assertIsNone(api.plain.requests[0].get_header("Authorization"))
        api.opener = _Opener(http_error(302, {"Location": "http://storage.example/archive"}), http_error(404))
        for _ in range(2):
            with self.assertRaises(route.ApiError):
                api.download("/repos/x/actions/artifacts/7/zip")


class RouteTest(Case):
    def setUp(self):
        super().setUp()
        self.quota(5000)
        self.api.answers[ARTIFACTS] = {"artifacts": []}
        self.event = pathlib.Path(self.enterContext(tempfile.TemporaryDirectory())) / "event.json"
        # By default a one-pull-request group from this repository itself.
        self.group([(7, REPO)])

    def quota(self, remaining):
        self.api.answers[RATE_LIMIT] = {"resources": {"core": {"limit": 15000, "remaining": remaining}}}

    def group(self, prs, **event):
        """Serve the comparison and pull requests of queue_chain(prs), and
        write its merge_group event (with `event`'s changes)."""
        comparison, pulls, base = queue_chain(prs)
        self.api.answers[COMPARE] = comparison
        self.api.answers.update(pulls)
        self.write_event(**{"base_sha": base, **event})
        return comparison, pulls

    def write_event(self, **changes):
        self.event.write_text(json.dumps({"merge_group": {
            "base_sha": LANDED, "head_sha": SHA, "base_ref": "refs/heads/dev", "head_ref": "refs/heads/" + BRANCH,
            **changes}}))

    def env(self, **changes):
        return {"MODE": "gce", "GITHUB_REPOSITORY": REPO, "GITHUB_REF": "refs/heads/" + BRANCH,
                "GITHUB_RUN_ID": str(PARENT), "GITHUB_RUN_ATTEMPT": "1", "THRESHOLD": "", "MAX": "42",
                "KILL_PCT": "", "GITHUB_SHA": SHA, "GITHUB_EVENT_PATH": str(self.event), **changes}

    def assert_hosted_by_the_fork_check(self, why, **env):
        """Hosted, no dispatch, and the fork check's warning names `why`."""
        self.said.clear()
        self.assertEqual(self.route(**env), "hosted")
        self.assertEqual(self.api.posts, [])
        warnings = [line for line in self.said if line.startswith("::warning title=Backend shard route::fork check: ")]
        self.assertEqual(len(warnings), 1, self.said)
        self.assertIn(why, warnings[0])
        self.assertTrue(warnings[0].endswith("; shards stay hosted"), warnings[0])

    def route(self, **changes):
        return route.route(self.api, self.env(**changes), now=self.clock.now, say=self.say)

    def ledgers(self, *groups):
        """The newest ledger first: one artifact per groups dict."""
        self.api.answers[ARTIFACTS] = {"artifacts": [
            ledger_artifact(n + 1, START - timedelta(minutes=n)) for n in range(len(groups))]}
        for n, found in enumerate(groups):
            self.api.answers[f"{ARTIFACTS}/{n + 1}/zip"] = ledger_zip(found)

    def test_off_or_unknown_modes_stay_hosted_without_any_call(self):
        # Exactly "gce" or "overflow", case-sensitive: GitHub's == in the
        # route job's condition ignores case, so "GCE" or "Overflow" can start
        # that job, but this comparison then dispatches nothing. The
        # Blacksmith values and anything else never route.
        for mode in ("", "hosted", "GCE", "Gce", "OVERFLOW", "Overflow", "overflow ", "gce\n", " gce", "gcp",
                     "blacksmith", "blacksmith-overflow", "Blacksmith", "true", "on"):
            with self.subTest(mode=mode):
                self.assertEqual(self.route(MODE=mode), "hosted")
        # The variable unset.
        unset = {key: value for key, value in self.env().items() if key != "MODE"}
        self.assertEqual(route.route(self.api, unset, now=self.clock.now, say=self.say), "hosted")
        self.assertEqual((self.api.gets, self.api.posts), ([], []))

    def test_gce_dispatches_onto_the_queue_branch_with_the_parent_run(self):
        self.assertEqual(self.route(), "gce")
        self.assertEqual(
            self.api.posts,
            [(DISPATCH, {"ref": BRANCH, "inputs": {"parent_run_id": str(PARENT), "parent_run_attempt": "1"}})],
        )
        # The fork check last before the dispatch: the comparison, then the
        # group's one pull request.
        self.assertEqual(self.api.gets, [RATE_LIMIT, f"{ARTIFACTS}?name={route.LEDGER_NAME}&per_page=100",
                                         COMPARE, pull_path(7)])
        self.assertIn(f"Fork check: 1 pull request(s) in this merge group, every one from {REPO}: #7.", self.said)

    def test_no_dispatch_when_gce_max_concurrent_cannot_hold_a_group(self):
        # The relay would decline every such group; dispatching would only make
        # its hosted shards wait for the watchdog. No call at all.
        for maximum in (None, "", "x", "0", "301", str(route.MIN_GROUP_SHARDS - 1), "1"):
            env = self.env(MAX=maximum) if maximum is not None else {
                k: v for k, v in self.env().items() if k != "MAX"}
            for mode in ("gce", "overflow"):
                with self.subTest(maximum=maximum, mode=mode):
                    self.assertEqual(route.route(self.api, {**env, "MODE": mode}, say=silent), "hosted")
        self.assertEqual((self.api.gets, self.api.posts), ([], []))
        self.assertEqual(self.route(MAX=str(route.MIN_GROUP_SHARDS)), "gce")

    def test_no_dispatch_while_the_token_quota_cannot_pay_for_one_group(self):
        for remaining in (0, route.ROUTE_MIN_QUOTA - 1):
            self.quota(remaining)
            with self.subTest(remaining=remaining):
                self.assertEqual(self.route(), "hosted")
        self.assertEqual(self.api.posts, [])
        for answer in ({"resources": {"core": {"remaining": "5000"}}}, {"resources": {}}, {},
                       route.ApiError("HTTP 502"), route.RateLimited("GET /rate_limit: rate-limited (HTTP 429)", 60)):
            self.api.answers[RATE_LIMIT] = answer
            with self.subTest(answer=answer):
                self.assertEqual(self.route(), "hosted")
        self.assertEqual(self.api.posts, [])
        self.quota(route.ROUTE_MIN_QUOTA)
        self.assertEqual(self.route(), "gce")

    def test_only_dev_merge_groups_are_dispatched(self):
        # main has no merge queue: its queue refs are never routed.
        for ref in ("refs/heads/dev", "refs/heads/gh-readonly-queue/release/pr-1-x",
                    "refs/heads/gh-readonly-queue/dev/x/pr-1", "refs/pull/1/merge", "",
                    "refs/heads/gh-readonly-queue/main/pr-7-" + "b" * 40):
            with self.subTest(ref=ref):
                self.assertEqual(self.route(GITHUB_REF=ref), "hosted")
        self.assertEqual((self.api.gets, self.api.posts), ([], []))
        self.assertIsNone(route.QUEUE_REF.fullmatch("refs/heads/gh-readonly-queue/main/pr-7-" + "b" * 40))
        self.assertIsNone(route.QUEUE_BRANCH.fullmatch("gh-readonly-queue/main/pr-7-" + "b" * 40))
        self.assertTrue(route.QUEUE_BRANCH.fullmatch(BRANCH))

    def test_a_refused_or_failed_dispatch_stays_hosted(self):
        for status in (403, 404, 422, 500, route.ApiError("timeout"), route.Stopped("POST x: refused (HTTP 403)")):
            self.api.post_status = status
            with self.subTest(status=status):
                self.assertEqual(self.route(), "hosted")
        self.api.post_status = 200  # a dispatch that also returns run details
        self.assertEqual(self.route(), "gce")

    def test_overflow_dispatches_only_at_the_threshold(self):
        queued = f"/repos/{REPO}/actions/runs"
        for count, threshold, expected in ((39, "", "hosted"), (40, "", "gce"), (41, "", "gce"), (5, "5", "gce"),
                                           (4, "5", "hosted"), (100, "0", "gce"), (39, "x", "hosted"),
                                           ("12", "1", "hosted"), (None, "1", "hosted")):
            self.api.answers[queued] = {"total_count": count}
            self.api.posts.clear()
            with self.subTest(count=count, threshold=threshold):
                self.assertEqual(self.route(MODE="overflow", THRESHOLD=threshold), expected)
                self.assertEqual(len(self.api.posts), 1 if expected == "gce" else 0)
        self.api.answers[queued] = route.ApiError("HTTP 502")
        self.assertEqual(self.route(MODE="overflow"), "hosted")

    def test_a_preemption_rate_above_the_kill_threshold_routes_nothing(self):
        # 6 of 50 routed shards preempted in the trailing 24 h: 12% > 10%.
        self.ledgers({f"{PARENT - 1}/1": record(START - timedelta(hours=2), 50, 6)})
        self.assertEqual(self.route(), "hosted")
        self.assertEqual(self.api.posts, [])
        warning = [line for line in self.said if "spot preemption kill" in line]
        self.assertEqual(len(warning), 1)
        self.assertIn("6 of 50 routed shards (12%)", warning[0])
        self.assertIn("GCE_PREEMPT_KILL_PCT (10%)", warning[0])
        # A higher threshold lets the same rate route.
        self.assertEqual(self.route(KILL_PCT="12"), "gce")

    def test_a_rate_at_the_threshold_still_routes(self):
        # "Exceeds": 5 of 50 is exactly 10%, not above it.
        self.ledgers({f"{PARENT - 1}/1": record(START - timedelta(hours=2), 50, 5)})
        self.assertEqual(self.route(), "gce")
        self.ledgers({f"{PARENT - 1}/1": record(START - timedelta(hours=2), 50, 1)})
        self.assertEqual(self.route(KILL_PCT="0"), "hosted")

    def test_only_the_trailing_24_hours_count(self):
        self.ledgers({
            f"{PARENT - 2}/1": record(START - timedelta(hours=25), 42, 42),
            f"{PARENT - 1}/1": record(START - timedelta(hours=1), 42, 4),
        })
        self.assertEqual(self.route(), "gce")  # 4 of 42 (9.5%); the older group no longer counts
        self.assertIn("Spot preemption in the trailing 24 h: 4 of 42 routed shards; kill above 10%.", self.said)

    def test_the_newest_two_ledgers_are_merged(self):
        # Two groups that wrote at once each carried the older record plus
        # their own: together they show 13 of 126.
        older = {f"{PARENT - 3}/1": record(START - timedelta(hours=3), 42, 0)}
        self.ledgers({**older, f"{PARENT - 1}/1": record(START - timedelta(hours=1), 42, 4)},
                     {**older, f"{PARENT - 2}/1": record(START - timedelta(hours=1), 42, 9)})
        self.assertEqual(self.route(), "hosted")  # 13 of 126 (10.3%)
        self.assertEqual(self.api.downloads, [f"{ARTIFACTS}/1/zip", f"{ARTIFACTS}/2/zip"])

    def test_lost_history_or_an_unreadable_ledger_routes_nothing(self):
        self.ledgers({f"{PARENT - 1}/1": record(START - timedelta(hours=1), 42, 0, history_lost=True)})
        self.assertEqual(self.route(), "hosted")
        self.assertTrue(any("lost history" in line for line in self.said))
        for broken in (b"not a zip", ledger_zip({"x/1": record(START)}),
                       ledger_zip({f"{PARENT}/1": record(START, 1, 2)}), route.ApiError("HTTP 502")):
            self.ledgers({})
            self.api.answers[f"{ARTIFACTS}/1/zip"] = broken
            with self.subTest(broken=broken):
                self.assertEqual(self.route(), "hosted")
        self.api.answers[ARTIFACTS] = {}
        self.assertEqual(self.route(), "hosted")
        self.assertEqual(self.api.posts, [])

    def test_shards_unfinished_at_the_result_readers_end_count_as_lost(self):
        # 2 preempted + 4 still running when their result reader ended (a
        # lost runner GitHub had not failed yet): 6 of 50, above 10%.
        self.ledgers({f"{PARENT - 1}/1": record(START - timedelta(hours=2), 50, 2, unfinished=4)})
        self.assertEqual(self.route(), "hosted")
        self.assertTrue(any("6 of 50 routed shards (12%)" in line for line in self.said))
        self.assertEqual(self.api.posts, [])

    def test_a_group_whose_outcomes_are_unknown_routes_nothing(self):
        self.ledgers({f"{PARENT - 1}/1": record(START - timedelta(hours=2), 42, 0, outcome_unknown=True)})
        self.assertEqual(self.route(), "hosted")
        self.assertTrue(any("spot preemption kill" in line and "outcomes are unknown" in line for line in self.said))
        # Once that record is older than 24 hours, routing resumes.
        self.ledgers({f"{PARENT - 1}/1": record(START - timedelta(hours=25), 42, 0, outcome_unknown=True)})
        self.assertEqual(self.route(), "gce")

    def test_an_implausible_record_makes_the_ledger_unreadable(self):
        # More shards than the pool can ever hold (a forged dilution), more
        # lost than routed, a non-boolean flag, or a time without a UTC
        # offset (never compared with an aware one: no TypeError): unreadable,
        # so hosted.
        for bad in (record(START, route.MAX_CONCURRENT + 1, 0), record(START, 42, 40, unfinished=3),
                    record(START, 42, 0, unfinished=-1), record(START, 42, 0, outcome_unknown=1),
                    record(START, 42, 0, history_lost="no"), {**record(START), "at": "2026-12-05T10:00:00"},
                    {**record(START), "at": "2026-12-05"}, {**record(START), "at": 1796464800}):
            self.ledgers({f"{PARENT - 1}/1": bad})
            with self.subTest(record=bad):
                self.assertEqual(self.route(), "hosted")
        self.assertEqual(self.api.posts, [])
        self.ledgers({f"{PARENT - 1}/1": record(START, route.MAX_CONCURRENT, 0)})
        self.assertEqual(self.route(), "gce")

    def test_a_trailing_day_routing_more_than_the_pool_can_take_is_unreadable(self):
        # Every one of the pool's GCE_MAX_CONCURRENT slots busy all day with
        # groups that each hold them for only the shortest a group can
        # (MIN_GROUP_MINUTES): the most a day can route, so the cap only
        # trips past anything the pool could really have done. At 42 slots:
        # 42 x (24 h / 10 min) = 6,048 shards; at the 300 maximum (or with
        # MAX unreadable) 43,200. More than that in the trailing 24 h is
        # unreadable: hosted.
        self.assertEqual(route.MIN_GROUP_MINUTES, 10)
        self.assertEqual(route.max_routed_24h(42), 6048)
        self.assertEqual(route.max_routed_24h(84), 12096)
        self.assertEqual(route.max_routed_24h(None), route.max_routed_24h(route.MAX_CONCURRENT))
        self.assertEqual(route.max_routed_24h(route.MAX_CONCURRENT), 43200)
        # A shorter group holds its slots for less, so more of them fit a day:
        # the cap follows the SHORTEST group, never the longest timeout.
        self.assertGreater(route.max_routed_24h(42),
                           42 * 24 * 60 // (route.SHARD_TIMEOUT_CAP_MINUTES + route.LOST_RUNNER_LAG_MINUTES))
        full = route.max_routed_24h(42) // 42
        # Keys from 1000 up: every one a valid group key (GROUP_KEY refuses
        # 0 and below, which would make the whole ledger unreadable).
        groups = {f"{1000 + n}/1": record(START - timedelta(minutes=9 * n), 42, 4) for n in range(full)}
        self.assertTrue(all(route.GROUP_KEY.fullmatch(key) for key in groups))
        self.ledgers(groups)
        self.assertEqual(self.route(MAX="42"), "gce")  # exactly at the cap: 576 of 6,048 lost (9.5%) routes
        self.ledgers({**groups, f"{1000 + full}/1": record(START - timedelta(hours=23), 1, 0)})
        self.assertEqual(self.route(MAX="42"), "hosted")
        self.assertTrue(any("6049 routed shards in the trailing 24 h" in line for line in self.said))
        self.assertEqual(len(self.api.posts), 1)
        # The same day fits a pool of 84.
        self.assertEqual(self.route(MAX="84"), "gce")
        # Records older than the trailing 24 h do not count toward the cap.
        self.ledgers({**groups, f"{1000 + full}/1": record(START - timedelta(hours=25), 1, 0)})
        self.assertEqual(self.route(MAX="42"), "gce")

    def test_ledgers_from_forks_or_other_branches_are_never_read(self):
        self.api.answers[ARTIFACTS] = {"artifacts": [
            ledger_artifact(1, START, branch="main"),
            ledger_artifact(2, START, head_repository_id=2),
            {**ledger_artifact(3, START), "expired": True},
            {**ledger_artifact(4, START), "name": "gce-preemption-ledger-x"},
            ledger_artifact(5, START, branch="gh-readonly-queue/main/pr-7-" + "b" * 40),
        ]}
        self.assertEqual(self.route(), "gce")
        self.assertEqual(self.api.downloads, [])

    def test_route_stays_inside_its_call_cap(self):
        # Every read route can make, with the longest chain the fork check
        # reads (MAX_GROUP_PRS pull requests): the cap exactly, the dispatch
        # its last call.
        self.api.cap = route.CALL_CAPS["route"]
        self.api.answers[f"/repos/{REPO}/actions/runs"] = {"total_count": 100}
        group = {f"{PARENT - 1}/1": record(START - timedelta(hours=1), 42, 0)}
        self.ledgers(group, group)
        self.group([(number, REPO) for number in range(1, route.MAX_GROUP_PRS + 1)])
        self.assertEqual(self.route(MODE="overflow"), "gce")
        self.assertEqual(self.api.counted, route.CALL_CAPS["route"])
        self.assertEqual(len(self.api.posts), 1)

    def test_a_group_all_from_this_repository_is_dispatched(self):
        # Three pull requests, all from future-agi/future-agi: the chain is
        # read from the group's head down to what has landed on dev (past the
        # event's base_sha, the entry ahead), then each pull request, newest
        # first.
        self.group([(11, REPO), (12, REPO), (13, REPO)])
        self.assertEqual(self.route(), "gce")
        self.assertEqual(self.api.gets[-4:], [COMPARE, pull_path(13), pull_path(12), pull_path(11)])
        self.assertEqual(len(self.api.posts), 1)
        self.assertIn(f"Fork check: 3 pull request(s) in this merge group, every one from {REPO}: #13, #12, #11.",
                      self.said)
        self.assertEqual(route.TRUSTED_REPO, "future-agi/future-agi")

    def test_one_fork_pull_request_sends_the_group_hosted(self):
        # Wherever the fork sits: the newest entry, in the middle, or the
        # oldest, below the event's base_sha (under HEADGREEN the entry ahead,
        # unlanded, whose code is in this group's checkout too).
        for prs in ([(11, REPO), (12, REPO), (13, FORK)], [(11, REPO), (12, FORK), (13, REPO)],
                    [(11, FORK), (12, REPO), (13, REPO)], [(13, FORK)]):
            self.api.gets.clear()
            fork = next(number for number, source in prs if source == FORK)
            self.group(prs)
            with self.subTest(prs=prs):
                self.assert_hosted_by_the_fork_check(f"pull request #{fork} comes from another repository ({FORK}),"
                                                     f" not {REPO}")
                # Reads stop at the fork: no pull request below it is read.
                self.assertEqual(self.api.gets[-1], pull_path(fork))
        # The same repository's name in another case, or a lookalike, is not it.
        for source in ("Future-AGI/future-agi", "future-agi/future-agi-fork", "future-agi/future-agi.git"):
            self.group([(13, source)])
            with self.subTest(source=source):
                self.assert_hosted_by_the_fork_check("pull request #13 comes from another repository")
        # A name of an unexpected shape is never printed.
        self.group([(13, "x::error::y/z w")])
        self.assert_hosted_by_the_fork_check("pull request #13 comes from another repository, not")
        self.assertFalse(any("x::error" in line for line in self.said))

    def test_a_deleted_fork_sends_the_group_hosted(self):
        # A deleted fork's pull request lists its head repository as null.
        self.group([(11, REPO), (12, None)])
        self.assert_hosted_by_the_fork_check("pull request #12 comes from a deleted repository (its head repository"
                                             " is null)")
        _, pulls = self.group([(12, REPO)])
        self.api.answers[pull_path(12)] = {**pulls[pull_path(12)], "head": {"sha": f"{12:040x}"}}
        self.assert_hosted_by_the_fork_check("pull request #12 comes from a deleted repository")

    def test_a_commit_that_cannot_be_mapped_to_a_pull_request_sends_the_group_hosted(self):
        def changed(prs, change):
            comparison, pulls = self.group(prs)
            change(comparison, pulls)
            self.api.answers[COMPARE] = comparison
            self.api.answers.update(pulls)

        newest = lambda comparison: comparison["commits"][-1]  # noqa: E731

        def unlisted(comparison, sha):
            # A commit on the chain that the comparison does not list (its
            # count matching, so only the chain walk can catch it).
            comparison["commits"] = [c for c in comparison["commits"] if c["sha"] != sha]
            comparison["total_commits"] = len(comparison["commits"])

        not_merge = f"commit {SHA[:12]} is not a merge-queue merge commit: it cannot be mapped to a pull request"
        cases = [
            # A plain commit on the chain (not a merge-queue merge commit).
            (not_merge, lambda c, p: newest(c).update(
                parents=newest(c)["parents"][:1], commit={"message": "fix: pushed onto the queue"})),
            # A two-parent commit whose subject names no pull request.
            (not_merge, lambda c, p: newest(c).update(commit={"message": "Merge branch 'dev' into feature"})),
            # The subject not at the start of the message.
            (not_merge, lambda c, p: newest(c).update(commit={"message": "Revert \"Merge pull request #12 from x\""})),
            # A three-parent (octopus) merge.
            (not_merge, lambda c, p: newest(c)["parents"].append({"sha": "d" * 40})),
            # A parent that is not a full commit SHA.
            (not_merge, lambda c, p: newest(c)["parents"][1].update(sha="d" * 12)),
            # The group's head commit itself missing from the comparison.
            (f"commit {SHA[:12]} of this group is not in the comparison: it cannot be mapped to a pull request",
             lambda c, p: unlisted(c, SHA)),
            # The pull request the subject names has another head.
            ("cannot be mapped to pull request #12 (its head is not that commit's second parent)",
             lambda c, p: p[pull_path(12)]["head"].update(sha="d" * 40)),
            # The subject names a pull request that does not exist (404).
            ("could not all be read", lambda c, p: p.update({pull_path(12): route.ApiError("GET /x: HTTP 404")})),
            # The pull request's number or target is not the commit's.
            ("does not target dev of this repository", lambda c, p: p[pull_path(12)]["base"].update(ref="main")),
            ("does not target dev of this repository",
             lambda c, p: p[pull_path(12)]["base"].update(repo={"full_name": FORK})),
            ("cannot be mapped to pull request #12", lambda c, p: p[pull_path(12)].update(number=13)),
        ]
        for why, change in cases:
            changed([(11, REPO), (12, REPO)], change)
            with self.subTest(why=why):
                self.assert_hosted_by_the_fork_check(why)
        # The oldest merge commit (below base_sha) missing from the comparison.
        comparison, _ = self.group([(11, REPO), (12, REPO)])
        comparison["commits"] = [c for c in comparison["commits"] if c["sha"] != f"{0xe000:040x}"]
        comparison["total_commits"] = len(comparison["commits"])
        self.api.answers[COMPARE] = comparison
        self.assert_hosted_by_the_fork_check(f"commit {0xe000:040x}"[:19] + " of this group is not in the comparison")

    def test_a_pull_request_count_that_does_not_match_sends_the_group_hosted(self):
        # Two merge commits naming one pull request.
        comparison, _ = self.group([(11, REPO), (12, REPO)])
        comparison["commits"][-1]["commit"]["message"] = "Merge pull request #11 from future-agi/again"
        self.api.answers[COMPARE] = comparison
        self.assert_hosted_by_the_fork_check("the pull request count does not match: 2 merge commits name 1 pull"
                                             " requests")
        # A comparison that lists fewer commits than it counts (never paged).
        comparison, _ = self.group([(11, REPO)])
        comparison["total_commits"] = 300
        self.assert_hosted_by_the_fork_check("lists 2 of its 300 commits")
        # More merge commits than the queue builds: hosted, the pull requests unread.
        self.api.gets.clear()
        self.group([(number, REPO) for number in range(1, route.MAX_GROUP_PRS + 2)])
        self.assert_hosted_by_the_fork_check(f"more than {route.MAX_GROUP_PRS} merge commits between dev and this"
                                             " group's head")
        self.assertNotIn(pull_path(1), self.api.gets)
        # Nothing between dev and the head: no pull request to vouch for.
        self.group([(11, REPO)])
        self.api.answers[COMPARE] = {"merge_base_commit": {"sha": SHA}, "total_commits": 0, "commits": []}
        self.assert_hosted_by_the_fork_check("no merge commit between dev and this group's head")
        # The event's base_sha is not on the chain (another queue's group).
        self.group([(11, REPO), (12, REPO)], base_sha="d" * 40)
        self.assert_hosted_by_the_fork_check("the event's base commit is not on this group's merge-commit chain")
        # base_sha may be what has landed (the first entry) or the entry ahead.
        for base in (LANDED, f"{0xe000:040x}"):
            self.group([(11, REPO), (12, REPO)], base_sha=base)
            with self.subTest(base=base):
                self.assertEqual(self.route(), "gce")

    def test_the_fork_checks_chain_matches_the_dev_queue(self):
        # MAX_GROUP_PRS is the dev queue's max_entries_to_build, and the chain
        # the fork check walks relies on its merge method MERGE (one
        # "Merge pull request #N" commit per pull request) and on HEADGREEN
        # (base_sha may be the entry ahead): a change to the queue's
        # ruleset must revisit fork_check. The queue is dev's only.
        ruleset = json.loads((SCRIPTS.parent / "merge-queue/dev.ruleset.json").read_text())
        queues = [rule["parameters"] for rule in ruleset["rules"] if rule["type"] == "merge_queue"]
        self.assertEqual(len(queues), 1)
        self.assertEqual(ruleset["conditions"]["ref_name"]["include"], [route.QUEUE_BASE_REF])
        self.assertEqual((queues[0]["max_entries_to_build"], queues[0]["merge_method"],
                          queues[0]["grouping_strategy"]), (route.MAX_GROUP_PRS, "MERGE", "HEADGREEN"))
        self.assertEqual(route.FORK_CHECK_CALLS, 1 + route.MAX_GROUP_PRS)
        self.assertEqual(route.QUEUE_BASE_REF, "refs/heads/dev")

    def test_an_api_error_in_the_fork_check_sends_the_group_hosted(self):
        for path, answer in (
            (COMPARE, route.ApiError("GET /repos/x/compare/dev...y: HTTP 502")),
            (COMPARE, route.ApiError("GET /repos/x/compare/dev...y: HTTP 404")),
            (COMPARE, route.RateLimited("GET /repos/x/compare/dev...y: rate-limited (HTTP 429, resets in 60 s)", 60)),
            (COMPARE, route.Stopped("GET /repos/x/compare/dev...y: refused (HTTP 403)")),
            (pull_path(11), route.ApiError("GET /repos/x/pulls/11: HTTP 500")),
            (pull_path(11), route.Stopped("GET /repos/x/pulls/11: refused (HTTP 403)")),
        ):
            self.group([(11, REPO), (12, REPO)])
            self.api.answers[path] = answer
            with self.subTest(path=path, answer=answer):
                self.assert_hosted_by_the_fork_check(f"{answer} (the group's pull requests could not all be read)")
        # An answer of an unexpected shape.
        for comparison in ({}, {"merge_base_commit": None, "commits": [], "total_commits": 0},
                           {"merge_base_commit": {"sha": LANDED}, "commits": "x", "total_commits": 1},
                           {"merge_base_commit": {"sha": LANDED}, "commits": [], "total_commits": "0"}):
            self.group([(11, REPO)])
            self.api.answers[COMPARE] = comparison
            with self.subTest(comparison=comparison):
                self.assert_hosted_by_the_fork_check("the comparison of dev with this group's head is unreadable")
        _, pulls = self.group([(11, REPO)])
        self.api.answers[pull_path(11)] = {**pulls[pull_path(11)], "head": "x"}
        self.assert_hosted_by_the_fork_check("unexpected payload (AttributeError)")

    def test_a_spent_budget_in_the_fork_check_sends_the_group_hosted(self):
        # Route's old cap of 6 (before the fork check): the rate limit, the
        # ledger listing, the comparison and two pull requests spend the five
        # calls a read may; the third pull request is never read, and the
        # dispatch is never sent.
        self.api.cap = 6
        self.group([(11, REPO), (12, REPO), (13, REPO)])
        self.assert_hosted_by_the_fork_check("this job's REST call budget of 6 is spent (the group's pull requests"
                                             " could not all be read)")
        self.assertEqual(self.api.gets[-2:], [pull_path(13), pull_path(12)])
        self.assertEqual(self.api.counted, 5)

    def test_the_event_must_be_this_runs_dev_merge_group(self):
        # Read from GITHUB_EVENT_PATH before any call: anything else is hosted
        # without a call.
        for env, event in (
            ({"GITHUB_EVENT_PATH": ""}, None),
            ({"GITHUB_EVENT_PATH": str(self.event.parent / "missing.json")}, None),
            ({}, {"base_ref": "refs/heads/main"}),
            ({}, {"head_sha": "d" * 40}),
            ({}, {"head_ref": "refs/heads/gh-readonly-queue/dev/pr-8-" + "b" * 40}),
            ({}, {"base_sha": SHA}),
            ({}, {"base_sha": "C" * 40}),
            ({}, {"base_sha": None}),
            ({"GITHUB_SHA": "d" * 40}, None),
        ):
            self.api.gets.clear()
            self.group([(7, REPO)])
            if event is not None:
                self.write_event(**event)
            with self.subTest(env=env, event=event):
                self.assert_hosted_by_the_fork_check("the merge_group event (GITHUB_EVENT_PATH) is missing", **env)
                self.assertEqual(self.api.gets, [])
        self.event.write_text("not json")
        self.assert_hosted_by_the_fork_check("the merge_group event (GITHUB_EVENT_PATH) is missing")
        env = {k: v for k, v in self.env().items() if k != "GITHUB_EVENT_PATH"}
        self.assertEqual(route.route(self.api, env, now=self.clock.now, say=silent), "hosted")


class WatchTest(Case):
    def env(self, **changes):
        return {"GITHUB_REPOSITORY": REPO, "GITHUB_SHA": SHA, "GITHUB_RUN_ID": str(PARENT),
                "GITHUB_RUN_ATTEMPT": "1", "SHARDS": SHARDS, "PICKUP_TIMEOUT_MIN": "", **changes}

    def serve(self, runs, jobs):
        self.api.answers[RUNS] = lambda at: {"workflow_runs": runs(at) if callable(runs) else runs}
        self.api.answers[GCE_JOBS] = lambda at: {"jobs": jobs(at) if callable(jobs) else jobs}

    def watch(self, **env):
        return route.watch(self.api, self.env(**env), now=self.clock.now, sleep=self.clock.sleep, say=self.say)

    def test_every_shard_with_a_runner_is_the_gce_leg(self):
        self.serve([gce_run()], [running(n) for n in NAMES] + [job("relay", "completed", "gh", "success")])
        self.assertEqual(self.watch(), {"leg": "gce", "run_id": str(GCE), "run_attempt": "1"})
        self.assertIn(f"{RUNS}?event=workflow_dispatch&head_sha={SHA}&per_page=100", self.api.gets)
        self.assertEqual(self.clock.at, START)

    def test_shards_picked_up_over_time_are_the_gce_leg(self):
        def jobs(at):
            return [running(n) if at >= START + timedelta(minutes=4 + i) else job(n) for i, n in enumerate(NAMES)]
        self.serve([gce_run()], jobs)
        self.assertEqual(self.watch()["leg"], "gce")
        # Reads at 0, 105, 315 and 735 s: the last shard had a runner at 6 minutes.
        self.assertEqual(self.clock.at - START, timedelta(seconds=735))

    def test_no_run_for_this_attempt_is_hosted_after_discovery(self):
        self.serve([gce_run(title=f"Backend GCE shards for run {PARENT} attempt 2"),
                    gce_run(title=f"Backend GCE shards for run {PARENT + 1} attempt 1", run_id=201)], [])
        self.assertEqual(self.watch(), {"leg": "hosted", "run_id": "", "run_attempt": ""})
        self.assertGreaterEqual(self.clock.at - START, timedelta(seconds=route.DISCOVERY_SECONDS))
        self.assertLessEqual(self.clock.at - START, timedelta(seconds=route.DISCOVERY_SECONDS) + LONGEST["watch"])

    def test_two_runs_with_this_title_fail_the_watchdog(self):
        # Never guessed between, and never "hosted" beside pool shards it
        # cannot account for: the job fails, so Backend Tests Pass fails.
        self.serve([gce_run(), gce_run(run_id=201)], [running(n) for n in NAMES])
        with self.assertRaises(route.Undecidable):
            self.watch()

    def test_a_run_that_ended_without_every_shard_is_hosted(self):
        # Capacity refused (no shard jobs), a failed start (for example an
        # unreachable pin: no jobs at all), its own pickup cancel, or guard skips.
        for conclusion, jobs in (
            ("success", [job("relay", "completed", "gh", "success")]),
            ("startup_failure", []),
            ("cancelled", [running(NAMES[0]), job(NAMES[1], "completed", "", "cancelled"), job(NAMES[2])]),
            ("success", [job(n, "completed", "", "skipped") for n in NAMES]),
        ):
            with self.subTest(conclusion=conclusion, jobs=len(jobs)):
                self.clock.at = START
                self.serve([gce_run("completed", conclusion)], jobs)
                self.assertEqual(self.watch(), {"leg": "hosted", "run_id": str(GCE), "run_attempt": "1"})
        # Listed as running, but every job it has is finished (the relay
        # declined the group, so pickup and the shard call were skipped).
        self.clock.at = START
        self.serve([gce_run()], [job("relay", "completed", "gh", "success"), job("backend", "completed", "", "skipped"),
                                 job("pickup", "completed", "", "skipped")])
        self.assertEqual(self.watch()["leg"], "hosted")

    def test_a_run_whose_listing_does_not_list_pickup_yet_has_not_ended(self):
        # Every listed job finished (the relay), but pickup and the shard
        # call wait on it and are not listed yet: not the run's end.
        relay_done = job("relay", "completed", "gh", "success")
        self.assertFalse(route.ended(gce_run(), [relay_done]))
        self.assertTrue(route.ended(gce_run(), [relay_done, job("pickup", "completed", "", "skipped")]))
        self.assertTrue(route.ended(gce_run("completed", "startup_failure"), []))
        self.assertIsNone(route.judge(gce_run(), [relay_done], NAMES, 10, START, say=self.say))
        # Read on: the shards get runners and pickup runs, so the pool.
        self.serve([gce_run()], lambda at: [relay_done] + (
            [running(n) for n in NAMES] + [running("pickup", "gh")] if at >= START + timedelta(minutes=4) else []))
        self.assertEqual(self.watch()["leg"], "gce")
        self.assertEqual(self.clock.at - START, timedelta(seconds=315))

    def test_a_shard_without_a_runner_past_the_pickup_timeout_is_hosted(self):
        created = START - timedelta(minutes=1)
        self.serve([gce_run()], [running(NAMES[0]), running(NAMES[1]), job(NAMES[2], created=created)])
        self.assertEqual(self.watch()["leg"], "hosted")
        waited = self.clock.at - created
        self.assertGreater(waited, timedelta(minutes=10))
        self.assertLessEqual(waited, timedelta(minutes=10) + LONGEST["watch"])

    def test_the_pickup_timeout_is_configurable(self):
        self.serve([gce_run()], [running(NAMES[0]), running(NAMES[1]), job(NAMES[2])])
        self.assertEqual(self.watch(PICKUP_TIMEOUT_MIN="3")["leg"], "hosted")
        # Not past 3 minutes at the read at 105 s; past it at the next, 315 s.
        self.assertEqual(self.clock.at - START, timedelta(seconds=315))

    def test_a_verdict_readable_late_in_the_window_is_read_at_its_end(self):
        # At the default timeout (10 minutes: a 25-minute window) the last
        # read is at the window itself, 1500 s. Shards that all have a runner
        # from 1300 s on are read there and chosen gce; the round-5 schedule
        # read last at 1110 s and ended hosted.
        def jobs(at):
            return [running(n) if at >= START + timedelta(seconds=1300) else job(n, created=at) for n in NAMES]
        self.serve([gce_run()], jobs)
        self.assertEqual(self.watch()["leg"], "gce")
        self.assertEqual(self.clock.at - START, timedelta(seconds=1500))

    def test_a_shard_listed_twice_is_hosted(self):
        self.serve([gce_run()], [running(n) for n in NAMES] + [running(NAMES[0])])
        self.assertEqual(self.watch()["leg"], "hosted")

    def test_api_errors_are_read_again_then_decided(self):
        calls = []

        def jobs(at):
            calls.append(at)
            if len(calls) < 3:
                return route.ApiError("HTTP 502")
            return {"jobs": [running(n) for n in NAMES]}
        self.serve([gce_run()], [])
        self.api.answers[GCE_JOBS] = jobs
        self.assertEqual(self.watch()["leg"], "gce")

    def test_shard_jobs_that_never_appear_end_hosted_within_the_budget(self):
        self.serve([gce_run()], [job("relay", "in_progress", "gh")])
        self.assertEqual(self.watch()["leg"], "hosted")
        self.assertLessEqual(self.clock.at - START, timedelta(minutes=10 + route.WATCHDOG_EXTRA_MINUTES))

    def test_a_listing_never_read_fails_the_watchdog_after_the_grace(self):
        # A dispatched run may exist unseen: failing (bounded) is the only
        # answer that cannot let both legs run a shard unnoticed.
        self.api.answers[RUNS] = route.ApiError("HTTP 502")
        with self.assertRaises(route.Undecidable):
            self.watch()
        self.assertGreaterEqual(self.clock.at - START,
                                timedelta(seconds=route.DISCOVERY_SECONDS + route.DISCOVERY_GRACE_SECONDS))
        self.assertLessEqual(self.clock.at - START,
                             timedelta(seconds=route.DISCOVERY_SECONDS + route.DISCOVERY_GRACE_SECONDS)
                             + LONGEST["watch"])

    def test_an_empty_listing_followed_by_failed_reads_is_never_hosted(self):
        # Read once (empty, before the dispatched run was listed), then
        # unreadable until the window ends: the LATEST read decides, and it
        # failed, so a run may exist unseen. Never "hosted" beside it.
        reads = []

        def runs(at):
            reads.append(at)
            return {"workflow_runs": []} if len(reads) == 1 else route.ApiError("HTTP 502")
        self.api.answers[RUNS] = runs
        with self.assertRaises(route.Undecidable) as raised:
            self.watch()
        self.assertIn("not readable", str(raised.exception))

    def test_a_stopped_listing_read_fails_at_once_and_is_named(self):
        # 403/429 stop the reads: never "hosted" beside a run it cannot see.
        for error, word in ((route.RateLimited("GET /x: rate-limited (HTTP 403, resets in 900 s)", 900),
                             "rate-limited"),
                            (route.Stopped("GET /x: refused (HTTP 403)"), "refused")):
            self.clock.at = START
            self.api.answers[RUNS] = error
            with self.subTest(word=word), self.assertRaises(route.Undecidable) as raised:
                self.watch()
            self.assertIn(word, str(raised.exception))
            self.assertEqual(self.clock.at, START)

    def test_a_403_or_429_after_the_run_is_known_fails_at_once(self):
        # The run is found, then its jobs answer 403 or 429: never "hosted"
        # (the result reader would stop on the same run, so it could not pass).
        for error, word in ((route.RateLimited("GET /x: rate-limited (HTTP 429, resets in 900 s)", 900),
                             "rate-limited"),
                            (route.Stopped("GET /x: refused (HTTP 403)"), "refused")):
            self.clock.at, self.said = START, []
            self.serve([gce_run()], [])
            self.api.answers[GCE_JOBS] = error
            with self.subTest(word=word), self.assertRaises(route.Undecidable) as raised:
                self.watch()
            self.assertIn(word, str(raised.exception))
            self.assertIn("jobs could not be read", str(raised.exception))
            self.assertEqual(self.clock.at, START)
            self.assertFalse(any("Shards run on hosted" in line for line in self.said))

    def test_a_spent_call_cap_after_the_run_is_known_is_hosted(self):
        # Only this job's own cap (the result reader has its own): hosted.
        self.serve([gce_run()], [])
        self.api.answers[GCE_JOBS] = route.BudgetSpent("GET /x: this job's REST call budget of 7 is spent")
        self.assertEqual(self.watch(), {"leg": "hosted", "run_id": str(GCE), "run_attempt": "1"})
        self.assertTrue(any("reads stopped" in line for line in self.said))

    def test_a_stopped_watchdog_and_result_reader_end_red_never_hosted(self):
        # Chained: the watchdog finds the run, then the token is refused. The
        # old answer (hosted) would have reached the result reader on the
        # hosted leg, which reads the same run and re-raises the stop: red
        # either way, but only after pool shards ran beside the hosted ones.
        # Now the watchdog itself fails, with no verdict for the gate.
        refused = route.Stopped("GET /x: refused (HTTP 403)")
        self.serve([gce_run()], [])
        self.api.answers[GCE_JOBS] = refused
        with self.assertRaises(route.Undecidable):
            self.watch()
        self.clock.at = START
        with self.assertRaises(route.Stopped):
            route.result(self.api, {"GITHUB_REPOSITORY": REPO, "SHARDS": SHARDS, "GCE_RUN_ID": str(GCE),
                                    "LEG": "hosted"}, now=self.clock.now, sleep=self.clock.sleep, say=self.say)
        # Pickup reads the failed watchdog (no marker step) as hosted and
        # cancels the GCE run.
        self.assertEqual(route.watchdog_leg([watchdog("completed", "failure", marker=None)]), "hosted")

    def test_a_listing_readable_again_within_the_grace_decides_on_that_read(self):
        # Unreadable at the first read past the discovery window (315 s), then
        # read (empty) at the next, inside the grace (735 s): that latest read
        # decides hosted.
        def runs(at):
            if START + timedelta(seconds=300) <= at < START + timedelta(seconds=600):
                return route.ApiError("HTTP 502")
            return {"workflow_runs": []}
        self.api.answers[RUNS] = runs
        self.assertEqual(self.watch(), {"leg": "hosted", "run_id": "", "run_attempt": ""})
        self.assertEqual(self.clock.at - START, timedelta(seconds=735))
        # Unreadable at 315 s and again at 735 s (still inside the grace):
        # read on, and the read at 1215 s (past the grace, empty) decides.
        self.clock.at = START

        def later(at):
            if START + timedelta(seconds=300) <= at < START + timedelta(seconds=1000):
                return route.ApiError("HTTP 502")
            return {"workflow_runs": []}
        self.api.answers[RUNS] = later
        self.assertEqual(self.watch(), {"leg": "hosted", "run_id": "", "run_attempt": ""})
        self.assertEqual(self.clock.at - START, timedelta(seconds=1215))

    def test_a_run_that_appears_after_failed_reads_is_judged(self):
        def runs(at):
            return route.ApiError("HTTP 502") if at < START + timedelta(minutes=4) else {"workflow_runs": [gce_run()]}
        self.serve([gce_run()], [running(n) for n in NAMES])
        self.api.answers[RUNS] = runs
        self.assertEqual(self.watch(), {"leg": "gce", "run_id": str(GCE), "run_attempt": "1"})

    def test_a_finished_pickup_sends_the_group_hosted(self):
        # Pickup finished (it cancelled this run) before every shard had a runner.
        self.serve([gce_run()], [running(NAMES[0]), job(NAMES[1]), job(NAMES[2]),
                                 job("pickup", "completed", "gh", "success")])
        self.assertEqual(self.watch()["leg"], "hosted")
        self.assertFalse(any("race" in line for line in self.said))

    def test_the_watchdog_stays_inside_its_call_cap(self):
        # Every read answers something new (never a 304): the worst case.
        self.api.cap = route.CALL_CAPS["watch"]
        later = START + timedelta(days=1)
        self.serve([gce_run()], lambda at: [job(n, created=later) for n in NAMES]
                   + [{**job("relay", "in_progress", "gh"), "updated_at": iso(at)}])
        self.assertEqual(self.watch()["leg"], "hosted")
        self.assertLessEqual(self.api.counted, route.CALL_CAPS["watch"])
        # At the maximum timeout (and a configured 30, cut to it) the whole
        # schedule fills the cap exactly and still fits: it ends on its own
        # bound, never on its cap.
        for value in (str(route.MAX_PICKUP_MINUTES), "30"):
            self.clock.at, self.api.counted, self.api.seen, self.said = START, 0, {}, []
            with self.subTest(timeout=value):
                self.assertEqual(self.watch(PICKUP_TIMEOUT_MIN=value)["leg"], "hosted")
                self.assertEqual(self.api.counted, route.CALL_CAPS["watch"])
                self.assertFalse(any("budget" in line for line in self.said))
                window = route.MAX_PICKUP_MINUTES + route.WATCHDOG_EXTRA_MINUTES
                self.assertTrue(any(f"no decision within {window} minutes" in line for line in self.said))

    def test_the_real_watch_never_exceeds_its_call_cap_at_any_allowed_timeout(self):
        # route.watch itself, not its schedule's arithmetic, at every allowed
        # GCE_PICKUP_TIMEOUT_MIN (1 to MAX_PICKUP_MINUTES): every read answers
        # something new (no 304), the run is found at once and no verdict
        # comes, so it reads its whole window. The count never exceeds the cap
        # and it ends on its own bound, never on the cap.
        cap = route.CALL_CAPS["watch"]
        later = START + timedelta(days=1)
        for limit in range(1, route.MAX_PICKUP_MINUTES + 1):
            self.clock.at, self.said = START, []
            self.api = FakeApi(self.clock, cap=cap)
            self.serve([gce_run()], lambda at: [job(n, created=later) for n in NAMES]
                       + [{**job("relay", "in_progress", "gh"), "updated_at": iso(at)}])
            with self.subTest(limit=limit):
                self.assertEqual(self.watch(PICKUP_TIMEOUT_MIN=str(limit))["leg"], "hosted")
                self.assertLessEqual(self.api.counted, cap)
                reads = route.poll_offsets(route.watch_seconds(limit), *route.SCHEDULES["watch"], last=True)
                self.assertEqual(self.api.counted, 1 + len(reads))
                self.assertEqual(self.clock.at - START, timedelta(seconds=route.watch_seconds(limit)))
                self.assertFalse(any("reads stopped" in line for line in self.said))
                self.assertTrue(any(f"no decision within {limit + route.WATCHDOG_EXTRA_MINUTES} minutes" in line
                                    for line in self.said))


class ResultTest(Case):
    def env(self, leg="gce", **changes):
        return {"GITHUB_REPOSITORY": REPO, "SHARDS": SHARDS, "GCE_RUN_ID": str(GCE), "LEG": leg, **changes}

    def result(self, leg="gce", **env):
        """(outcomes, rerun legs); the late keys in self.late."""
        outcomes, rerun, self.late = route.result(self.api, self.env(leg, **env), now=self.clock.now,
                                                  sleep=self.clock.sleep, say=self.say)
        return outcomes, rerun

    def jobs(self, jobs):
        self.api.answers[GCE_JOBS] = jobs if callable(jobs) else {"jobs": jobs}

    def test_every_outcome_class(self):
        self.jobs([
            job(NAMES[0], "completed", "fagi-11-81", "success"),
            job(NAMES[1], "completed", "fagi-11-82", "failure"),
            job(NAMES[2], "completed", "fagi-11-83", "timed_out"),
        ])
        self.assertEqual(self.result(), ({"main/1": "success", "main/2": "failure", "agentic_eval/1": "failure"}, []))
        self.jobs([job(NAMES[0], "completed", "", "skipped"), job(NAMES[1], "completed", "fagi-11-82", "cancelled")])
        self.assertEqual(self.result(), (dict.fromkeys(KEYS, "none"), []))
        self.jobs([running(NAMES[0]), running(NAMES[0]), job(NAMES[1])])
        self.assertEqual(self.result(), ({"main/1": "failure", "main/2": "none", "agentic_eval/1": "none"}, []))

    def test_the_pool_leg_is_read_until_every_job_has_finished(self):
        done = START + timedelta(minutes=40)
        self.jobs(lambda at: {"jobs": [
            job(n, "completed", "fagi-11-81", "success") if at >= done else running(n) for n in NAMES]
            + ([merged()] if at >= done else [])})
        self.assertEqual(self.result(), (dict.fromkeys(KEYS, "success"), []))
        self.assertGreaterEqual(self.clock.at, done)
        self.assertLessEqual(self.clock.at - done, LONGEST["result-gce"])

    def test_the_pool_leg_waits_for_the_merge_job(self):
        # Every shard finished but the merge job is not listed yet (a job
        # waiting on `needs`), then still running: the run has not ended, so
        # collection never reads the merged records before they exist.
        # The read at 10 minutes sees every shard finished: the next reads
        # are 5 minutes after it, then every 10 (15, 25, 35, 45).
        shards = [passed(n) for n in NAMES]
        listed = START + timedelta(minutes=35)
        done = START + timedelta(minutes=45)
        self.jobs(lambda at: {"jobs": shards + ([] if at < listed else [merged("in_progress", None)] if at < done
                                                else [merged()])})
        self.assertEqual(self.result(), (dict.fromkeys(KEYS, "success"), []))
        self.assertEqual(self.clock.at - START, timedelta(minutes=45))
        # After a fallback the GCE run was cancelled: no merge job is waited for.
        self.clock.at = START
        self.jobs([job(n, "completed", "fagi-11-81", "cancelled") for n in NAMES])
        self.result("hosted")
        self.assertEqual(self.clock.at - START, timedelta(seconds=route.SCHEDULES["result-hosted"][0]))

    def test_the_merge_job_is_read_five_minutes_after_the_last_shard_is_seen(self):
        # The common case: the merge job gets a runner at once and ends
        # within its 5-minute timeout. The shards finish at 38 minutes, the
        # read at 40 sees them all and the merge job still running, the next
        # read is at 45 (40 + MERGE_WAIT_SECONDS), not at 50.
        shards_done = START + timedelta(minutes=38)
        merge_done = START + timedelta(minutes=41)

        def jobs(at):
            if at < shards_done:
                return {"jobs": [{**running(n), "updated_at": iso(at)} for n in NAMES]}
            return {"jobs": [passed(n) for n in NAMES] + [merged() if at >= merge_done else merged("in_progress", None)]}
        self.jobs(jobs)
        self.api.cap = route.CALL_CAPS["result"]
        self.assertEqual(self.result(), (dict.fromkeys(KEYS, "success"), []))
        self.assertEqual(self.clock.at - START, timedelta(minutes=45))
        self.assertEqual(self.api.counted, 5)  # 10, 20, 30, 40, then 45

    def test_a_merge_job_that_never_ends_stays_inside_the_cap_and_the_window(self):
        # The merge wait takes the place of later reads, never adds one: with
        # every read a changed answer, the reader stops on its own schedule
        # (8 reads at most, none past 80 minutes), never on a spent cap
        # (which would fail it: BudgetSpent is a Stopped).
        for settled in (10, 70):
            self.clock.at, self.said = START, []
            self.api.cap, self.api.counted, self.api.seen = route.CALL_CAPS["result"], 0, {}
            done = START + timedelta(minutes=settled)

            def jobs(at, done=done):
                if at < done:
                    return {"jobs": [{**running(n), "updated_at": iso(at)} for n in NAMES]}
                return {"jobs": [passed(n) for n in NAMES] + [{**merged("in_progress", None), "updated_at": iso(at)}]}
            self.jobs(jobs)
            with self.subTest(settled=settled):
                self.assertEqual(self.result()[0], dict.fromkeys(KEYS, "success"))
                self.assertEqual(self.api.counted, route.CALL_CAPS["result"])
                # Seen at 10: 15, 25, ... 75. Seen at 70: 75 is the eighth read.
                self.assertEqual(self.clock.at - START, timedelta(minutes=75))
                self.assertLessEqual(self.clock.at - START, timedelta(seconds=route.RESULT_SECONDS["gce"]))

    def test_a_run_still_going_at_the_budget_reports_running(self):
        self.jobs([running(n) for n in NAMES])
        self.assertEqual(self.result("hosted"), (dict.fromkeys(KEYS, "running"), []))
        # After a fallback the last read is at RESULT_SECONDS["hosted"] itself.
        self.assertEqual(self.clock.at - START, timedelta(seconds=route.RESULT_SECONDS["hosted"]))
        self.assertEqual(self.api.gets.count(f"{GCE_JOBS}?filter=latest&per_page=100&page=1"), 6)
        self.clock.at = START
        self.assertEqual(self.result("gce"), (dict.fromkeys(KEYS, "running"), []))
        self.assertLessEqual(self.clock.at - START, timedelta(seconds=route.RESULT_SECONDS["gce"]))
        self.assertGreater(self.clock.at - START,
                           timedelta(seconds=route.RESULT_SECONDS["gce"]) - LONGEST["result-gce"])

    def test_a_preempted_shard_is_rerun_hosted_that_shard_only(self):
        self.jobs([passed(NAMES[0]), lost(NAMES[1]), passed(NAMES[2], "fagi-11-83")])
        outcomes, rerun = self.result()
        self.assertEqual(outcomes, {"main/1": "success", "main/2": "preempted", "agentic_eval/1": "success"})
        self.assertEqual(rerun, [LEGS[1]])  # the plan's own leg: same suite, group, markers and timeout
        self.assertTrue(any("main/2: the GCE runner was lost" in line and "re-runs" in line for line in self.said))

    def test_a_failed_gce_test_is_red_and_never_rerun(self):
        self.jobs([passed(NAMES[0]), failed(NAMES[1], "Run shard"), passed(NAMES[2], "fagi-11-83")])
        self.assertEqual(self.result(), ({"main/1": "success", "main/2": "failure", "agentic_eval/1": "success"}, []))
        self.assertIn("main/2: failed on the GCE pool (a test or step failure): red, never re-run.", self.said)

    def test_a_failed_gce_step_is_red_and_never_rerun(self):
        self.jobs([passed(NAMES[0]), failed(NAMES[1], "Migrate the test database from zero"),
                   passed(NAMES[2], "fagi-11-83")])
        self.assertEqual(self.result(), ({"main/1": "success", "main/2": "failure", "agentic_eval/1": "success"}, []))

    def test_runner_lost_needs_every_part_of_the_proof(self):
        self.assertTrue(route.runner_lost(lost(NAMES[1])))
        proof = lost(NAMES[1])
        for case, changed in (
            ("a hosted runner", {**proof, "runner_name": "GitHub Actions 12"}),
            ("no runner", {**proof, "runner_name": ""}),
            ("timed out", {**proof, "conclusion": "timed_out"}),
            ("cancelled", {**proof, "conclusion": "cancelled"}),
            ("still running", {**proof, "status": "in_progress"}),
            ("every step finished", {**proof, "steps": [step("Set up job"), step("Run shard")]}),
            ("a failed step too", {**proof, "steps": proof["steps"] + [step("Post", "completed", "failure")]}),
            ("a cancelled step", {**proof, "steps": [step("Run shard", "completed", "cancelled"),
                                                     step("Upload", "queued", None)]}),
            ("a timed-out step", {**proof, "steps": [step("Run shard", "completed", "timed_out"),
                                                     step("Upload", "queued", None)]}),
            ("no steps", {**proof, "steps": []}),
            ("unreadable steps", {**proof, "steps": None}),
            ("a malformed step", {**proof, "steps": proof["steps"] + ["x"]}),
            ("a test failure", failed(NAMES[1], "Run shard")),
            ("a step error", failed(NAMES[1], "Set up job")),
        ):
            with self.subTest(case=case):
                self.assertFalse(route.runner_lost(changed))
                self.assertNotEqual(route.classify([changed]), "preempted")

    def test_a_preempted_shard_after_a_fallback_is_reported_but_never_rerun(self):
        # On the hosted leg every shard already runs hosted: no rerun, and the
        # gate counts any GCE outcome but "none" as a second leg (an accepted
        # red, README "Spot preemption").
        self.jobs([lost(NAMES[1])])
        self.assertEqual(self.result("hosted"), ({"main/1": "none", "main/2": "preempted", "agentic_eval/1": "none"}, []))

    def test_a_preempted_shard_is_rerun_only_when_seen_within_its_timeout_plus_the_lag(self):
        # This plan's longest shard job runs at most 45 minutes, and GitHub
        # may take 15 more to fail a lost runner's job: the bound is 60
        # minutes from this job's start (every shard started before it).
        # These jobs carry no completed_at, so the read that first saw them
        # finished stands in. Seen at 30 minutes: re-run. At 60 (its runner
        # lost at minute 44, failed 15 later): re-run. At 70, past the bound:
        # red, and late (only a shard that was not re-run is late).
        self.assertEqual(route.rerun_cutoff(route.plan_legs(SHARDS)), (45 + 15) * 60)
        for done, rerun, late in ((30, [LEGS[1]], []), (60, [LEGS[1]], []), (70, [], ["main/2"])):
            self.clock.at, self.said = START, []
            end = START + timedelta(minutes=done)
            self.jobs(lambda at, end=end: {"jobs": [passed(NAMES[0]), lost(NAMES[1]), passed(NAMES[2]), merged()]
                                           if at >= end
                                           else [{**running(n), "updated_at": iso(at)} for n in NAMES]})
            with self.subTest(done=done):
                outcomes, found = self.result()
                self.assertEqual(outcomes["main/2"], "preempted")
                self.assertEqual(found, rerun)
                self.assertEqual(self.late, late)
                self.assertEqual(self.clock.at - START, timedelta(minutes=done))
                self.assertEqual(any("NOT re-run" in line for line in self.said), not rerun)

    def test_one_preempted_shard_too_late_means_none_reruns(self):
        # main/1 lost and seen at 30 minutes (in time), main/2 seen at 70
        # (past this plan's 60-minute bound): main/2 keeps the group red, so
        # main/1 does not take a hosted runner for a rerun either.
        def jobs(at):
            first = lost(NAMES[0]) if at >= START + timedelta(minutes=25) else running(NAMES[0])
            second = lost(NAMES[1]) if at >= START + timedelta(minutes=65) else running(NAMES[1])
            return {"jobs": [{**first, "updated_at": iso(at)}, {**second, "updated_at": iso(at)}, passed(NAMES[2])]
                    + ([merged()] if at >= START + timedelta(minutes=65) else [])}
        self.jobs(jobs)
        outcomes, rerun = self.result()
        self.assertEqual((outcomes["main/1"], outcomes["main/2"], rerun, self.late),
                         ("preempted", "preempted", [], ["main/2"]))
        self.assertEqual(len([line for line in self.said if "NOT re-run" in line]), 2)
        # main/1 was in time: not re-run only because of main/2, and not late.
        self.assertTrue(any("main/1" in line and "another preempted shard finished too late" in line
                            for line in self.said))
        # Both in time: both re-run.
        self.clock.at, self.said = START, []
        self.jobs(lambda at: {"jobs": [lost(NAMES[0]), lost(NAMES[1]), passed(NAMES[2]), merged()]})
        self.assertEqual(self.result()[1], [LEGS[0], LEGS[1]])

    def test_the_rerun_bound_follows_the_shard_jobs_own_timeout(self):
        # A plan whose longest leg runs the trusted workflow's whole 60
        # minutes: the bound is 75. A runner lost at minute 58 and failed at
        # 72 (its completed_at) still re-runs, though first read at 80; the
        # 60-minute bound before it turned this red.
        legs = [{**LEGS[0], "timeout": 60}, LEGS[1], LEGS[2]]
        shards = json.dumps({"include": legs}, separators=(",", ":"))
        self.assertEqual(route.rerun_cutoff(route.plan_legs(shards)), 75 * 60)
        end = START + timedelta(minutes=72)
        self.jobs(lambda at: {"jobs": [{**lost(NAMES[0]), "completed_at": iso(end)}, passed(NAMES[1]),
                                       passed(NAMES[2]), merged()] if at >= end
                              else [{**running(n), "updated_at": iso(at)} for n in NAMES]})
        outcomes, found = self.result(SHARDS=shards)
        self.assertEqual((outcomes["main/1"], found, self.late), ("preempted", [legs[0]], []))
        self.assertEqual(self.clock.at - START, timedelta(minutes=80))
        # A leg timeout above the trusted workflow's cap, or unreadable, runs
        # (and is bounded) at the cap.
        for timeout in (90, "45", None, 0, True):
            with self.subTest(timeout=timeout):
                plan = {"a/1": {**LEGS[2], "timeout": timeout}, "b/1": LEGS[2]}
                self.assertEqual(route.rerun_cutoff(plan), (route.SHARD_TIMEOUT_CAP_MINUTES + 15) * 60)
        # Every admitted bound is read within the pool leg's window.
        offsets = route.poll_offsets(route.RESULT_SECONDS["gce"], *route.SCHEDULES["result-gce"])
        self.assertLessEqual((route.SHARD_TIMEOUT_CAP_MINUTES + route.LOST_RUNNER_LAG_MINUTES) * 60, offsets[-1])

    def test_the_rerun_bound_is_judged_by_the_shards_own_completed_at(self):
        # Legs of 50 minutes: the bound is 65, and the first read at or after
        # it is at 70. A shard that finished at 67 is past the bound though
        # first read at 70 (red, late). One that finished at 64 but was first
        # read at 80, the read at 70 having failed, is in time (re-run).
        legs = [{**LEGS[0], "timeout": 50}, LEGS[1], LEGS[2]]
        shards = json.dumps({"include": legs}, separators=(",", ":"))
        self.assertEqual(route.rerun_cutoff(route.plan_legs(shards)), 65 * 60)
        for finished, broken, read, rerun, late in ((67, None, 70, [], ["main/1"]), (64, 70, 80, [legs[0]], [])):
            self.clock.at, self.said = START, []
            done = START + timedelta(minutes=finished)
            failing = START + timedelta(minutes=broken) if broken else None

            def jobs(at, done=done, failing=failing):
                if at == failing:
                    return route.ApiError("HTTP 502")
                if at < done:
                    return {"jobs": [{**running(n), "updated_at": iso(at)} for n in NAMES]}
                return {"jobs": [{**lost(NAMES[0]), "completed_at": iso(done)}, passed(NAMES[1]), passed(NAMES[2]),
                                 merged()]}
            self.jobs(jobs)
            with self.subTest(finished=finished):
                outcomes, found = self.result(SHARDS=shards)
                self.assertEqual((outcomes["main/1"], found, self.late), ("preempted", rerun, late))
                self.assertEqual(self.clock.at - START, timedelta(minutes=read))
                self.assertEqual(any("finished more than 65 minutes" in line for line in self.said), not rerun)

    def test_a_clean_pool_leg_names_no_race(self):
        # The race itself is in RaceTest; here: no race line without a "none" shard.
        self.jobs([passed(n) for n in NAMES] + [job("pickup", "completed", "gh", "success")])
        self.assertEqual(self.result()[0], dict.fromkeys(KEYS, "success"))
        self.assertFalse(any("race" in line for line in self.said))

    def test_an_unreadable_or_stopped_run_fails_the_job(self):
        self.api.answers[GCE_JOBS] = route.ApiError("HTTP 502")
        with self.assertRaises(route.ApiError):
            self.result("hosted")
        self.clock.at = START
        self.api.answers[GCE_JOBS] = route.Stopped("GET /x: refused (HTTP 403)")
        with self.assertRaises(route.Stopped):
            self.result("gce")
        self.assertEqual(self.clock.at - START, timedelta(seconds=route.SCHEDULES["result-gce"][0]))
        for env in ({"GCE_RUN_ID": ""}, {"GCE_RUN_ID": "0"}, {"LEG": "both"}):
            with self.subTest(env=env), self.assertRaises(ValueError):
                route.result(self.api, {**self.env(), **env}, now=self.clock.now, sleep=self.clock.sleep, say=silent)

    def test_the_result_reader_stays_inside_its_call_cap(self):
        self.api.cap = route.CALL_CAPS["result"]
        self.jobs(lambda at: {"jobs": [{**running(n), "updated_at": iso(at)} for n in NAMES]})
        self.assertEqual(self.result("gce")[0], dict.fromkeys(KEYS, "running"))
        self.assertLessEqual(self.api.counted, route.CALL_CAPS["result"])


def gate_script():
    text = (SCRIPTS.parent / "workflows/backend-ci.yml").read_text()
    job_text = text.split("\n  backend-tests:\n", 1)[1]
    return job_text.split("          jq -e '\n", 1)[1].split("          ' <<<\"$NEEDS\"", 1)[0]


class VerdictTest(Case):
    """The four preemption cases end to end: the result reader's outputs on a
    constructed jobs listing, then Backend Tests Pass's own jq verdict."""

    def setUp(self):
        super().setUp()
        self.script = gate_script()

    def outputs(self, jobs):
        self.api.answers[GCE_JOBS] = jobs if callable(jobs) else {"jobs": jobs}
        self.clock.at = START
        outcomes, rerun, _ = route.result(self.api, {"GITHUB_REPOSITORY": REPO, "SHARDS": SHARDS,
                                                     "GCE_RUN_ID": str(GCE), "LEG": "gce"},
                                          now=self.clock.now, sleep=self.clock.sleep, say=silent)
        # Exactly as main() writes them.
        return (json.dumps(outcomes, sort_keys=True, separators=(",", ":")),
                json.dumps({"include": rerun}, separators=(",", ":")) if rerun else "")

    def accepts(self, shards, rerun, rerun_result):
        needs = {
            "changes": {"result": "success", "outputs": {
                # SHARDS plans no Metrics leg, so the plan's Metrics flag is off.
                "backend": "true", "metrics": "false", "update_safety": "false", "executor_base": "false",
                "internal": "false", "shards": SHARDS}},
            "policy-self-test": {"result": "success"},
            "update-safety": {"result": "success"},
            "code-executor-base-pin": {"result": "skipped"},
            "test": {"result": "skipped"},
            "gce": {"result": "success", "outputs": {"leg": "gce", "run_id": str(GCE), "run_attempt": "1"}},
            "gce-result": {"result": "success", "outputs": {"shards": shards, "rerun": rerun}},
            "gce-rerun": {"result": rerun_result},
            **{name: {"result": "success"} for name in (
                "plan", "collection", "terminal-parity", "trajectdb-scale", "saml-multiworker",
                "migrated-database", "agentic-eval", "slim-smoke", "attachment-schema-isolated")},
        }
        done = subprocess.run(["jq", "-e", self.script], input=json.dumps(needs), text=True, capture_output=True)
        return done.returncode == 0

    def test_every_shard_passing_on_the_pool_is_green(self):
        self.assertTrue(self.accepts(*self.outputs([passed(n) for n in NAMES]), "skipped"))

    def test_preempted_then_the_hosted_rerun_passes_is_green(self):
        shards, rerun = self.outputs([passed(NAMES[0]), lost(NAMES[1]), passed(NAMES[2])])
        self.assertEqual(json.loads(rerun), {"include": [LEGS[1]]})
        self.assertTrue(self.accepts(shards, rerun, "success"))
        # Never a pass or a skipped leg on its own.
        for missing in ("skipped", "cancelled"):
            with self.subTest(rerun=missing):
                self.assertFalse(self.accepts(shards, rerun, missing))
        self.assertFalse(self.accepts(shards, "", "skipped"))
        # A rerun of another shard than the preempted one is never accepted.
        other = json.dumps({"include": [LEGS[0]]}, separators=(",", ":"))
        self.assertFalse(self.accepts(shards, other, "success"))

    def test_preempted_then_the_hosted_rerun_fails_is_red(self):
        shards, rerun = self.outputs([passed(NAMES[0]), lost(NAMES[1]), passed(NAMES[2])])
        self.assertFalse(self.accepts(shards, rerun, "failure"))

    def test_a_gce_test_failure_is_red_and_not_rerun(self):
        shards, rerun = self.outputs([passed(NAMES[0]), failed(NAMES[1], "Run shard"), passed(NAMES[2])])
        self.assertEqual(rerun, "")  # the rerun job's condition then skips it
        self.assertFalse(self.accepts(shards, rerun, "skipped"))
        # Even a rerun that ran anyway cannot turn it green.
        self.assertFalse(self.accepts(shards, json.dumps({"include": [LEGS[1]]}), "success"))

    def test_a_gce_step_error_is_red_and_not_rerun(self):
        shards, rerun = self.outputs([passed(NAMES[0]), failed(NAMES[1], "Set up job"), passed(NAMES[2])])
        self.assertEqual(rerun, "")
        self.assertFalse(self.accepts(shards, rerun, "skipped"))

    def test_preempted_too_late_for_a_rerun_is_red(self):
        # The shard was seen lost only past its timeout plus the lag
        # (rerun_cutoff): no rerun, and the preempted shard has no passing leg.
        end = START + timedelta(seconds=route.rerun_cutoff(route.plan_legs(SHARDS)) + 600)
        shards, rerun = self.outputs(lambda at: {"jobs": [passed(NAMES[0]), lost(NAMES[1]), passed(NAMES[2])]
                                                 if at >= end else [{**running(n), "updated_at": iso(at)}
                                                                    for n in NAMES]})
        self.assertEqual(json.loads(shards)["main/2"], "preempted")
        self.assertEqual(rerun, "")
        self.assertFalse(self.accepts(shards, rerun, "skipped"))


class RelayTest(Case):
    def env(self, **changes):
        return {"GITHUB_REPOSITORY": REPO, "GITHUB_SHA": SHA, "GITHUB_REF": "refs/heads/" + BRANCH,
                "PARENT_RUN_ID": str(PARENT), "PARENT_RUN_ATTEMPT": "1", **changes}

    def parent(self, **changes):
        return {"id": PARENT, "event": "merge_group", "path": route.QUEUE_PATH, "name": "Backend merge queue",
                "head_repository": {"full_name": REPO}, "head_sha": SHA, "head_branch": BRANCH,
                "run_attempt": 1, "status": "in_progress", **changes}

    def relay(self, **env):
        return route.relay(self.api, self.env(**env), now=self.clock.now, sleep=self.clock.sleep, say=self.say)

    def test_waits_for_the_plan_then_needs_a_waiting_watchdog(self):
        plan_done = START + timedelta(minutes=9)
        self.api.answers[PARENT_RUN] = self.parent()
        self.api.answers[PARENT_JOBS] = lambda at: {"jobs": [
            job("backend / changes", "completed", "gh", "success"),
            job("backend / plan", "completed", "gh", "success") if at >= plan_done else running("backend / plan", "gh"),
        ] + ([job("backend / GCE shards")] if at >= plan_done + timedelta(minutes=1) else [])}
        self.assertTrue(self.relay())
        # Reads at 2, 4, 8 and 16 minutes: the plan and its watchdog are seen at 16.
        self.assertEqual(self.clock.at - START, timedelta(minutes=16))
        # The parent run is read once (its binding), then only its jobs.
        self.assertEqual([p.split("?")[0] for p in self.api.gets].count(PARENT_RUN), 1)

    def test_declines_anything_but_a_live_matching_merge_group(self):
        cases = {
            "push": self.parent(event="push"),
            "other workflow": self.parent(path=".github/workflows/release.yml"),
            "fork": self.parent(head_repository={"full_name": "someone/future-agi"}),
            "other commit": self.parent(head_sha="c" * 40),
            "other branch": self.parent(head_branch="gh-readonly-queue/dev/pr-8-" + "c" * 40),
            "re-run": self.parent(run_attempt=2),
            "finished": self.parent(status="completed"),
        }
        self.api.answers[PARENT_JOBS] = {"jobs": [job("backend / plan", "completed", "gh", "success"),
                                                  job("backend / GCE shards")]}
        for case, parent in cases.items():
            self.api.answers[PARENT_RUN] = parent
            with self.subTest(case=case):
                self.assertFalse(self.relay())
        self.api.answers[PARENT_RUN] = self.parent()
        for env in ({"GITHUB_REF": "refs/heads/dev"}, {"PARENT_RUN_ID": "x"}, {"PARENT_RUN_ATTEMPT": "0"}):
            with self.subTest(env=env):
                self.assertFalse(self.relay(**env))

    def test_declines_a_failed_plan_or_a_watchdog_that_already_decided(self):
        self.api.answers[PARENT_RUN] = self.parent()
        for jobs in (
            [job("backend / plan", "completed", "gh", "failure")],
            [job("backend / plan", "completed", "gh", "success"), job("backend / GCE shards", "completed", "gh", "success")],
            [job("backend / plan", "completed", "gh", "success"), job("backend / GCE shards", "completed", "", "skipped")],
        ):
            self.api.answers[PARENT_JOBS] = {"jobs": jobs}
            with self.subTest(jobs=jobs):
                self.assertFalse(self.relay())

    def test_gives_up_without_a_watchdog_or_a_plan(self):
        self.api.answers[PARENT_RUN] = self.parent()
        self.api.answers[PARENT_JOBS] = {"jobs": [job("backend / plan", "completed", "gh", "success")]}
        self.assertFalse(self.relay())
        self.assertLessEqual(self.clock.at - START,
                             timedelta(seconds=route.SCHEDULES["relay"][0] + route.WATCHDOG_APPEARS_SECONDS)
                             + LONGEST["relay"])
        self.clock.at = START
        self.api.answers[PARENT_JOBS] = {"jobs": [running("backend / plan", "gh")]}
        self.assertFalse(self.relay())
        self.assertLessEqual(self.clock.at - START, timedelta(seconds=route.RELAY_SECONDS))

    def test_a_stopped_read_declines_at_once(self):
        self.api.answers[PARENT_RUN] = self.parent()
        self.api.answers[PARENT_JOBS] = route.RateLimited("GET /x: rate-limited (HTTP 429, resets in 60 s)", 60)
        self.assertFalse(self.relay())
        self.assertEqual(self.clock.at - START, timedelta(seconds=route.SCHEDULES["relay"][0]))

    def test_the_relay_stays_inside_its_call_cap(self):
        self.api.cap = route.CALL_CAPS["relay"]
        self.api.answers[PARENT_RUN] = self.parent()
        self.api.answers[PARENT_JOBS] = lambda at: {"jobs": [{**running("backend / plan", "gh"), "updated_at": iso(at)}]}
        self.assertFalse(self.relay())
        self.assertEqual(self.api.counted, route.CALL_CAPS["relay"])


class CapacityTest(Case):
    def setUp(self):
        super().setUp()
        self.dir = pathlib.Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.plan = self.dir / "plan.json"
        self.write()
        self.listing("queued", [])
        self.listing("in_progress", [{"id": GCE}])

    def listing(self, status, runs, total=None):
        self.api.answers[f"{RUNS}?status={status}&per_page=100"] = {
            "total_count": len(runs) if total is None else total, "workflow_runs": runs}

    def write(self, **changes):
        self.plan.write_text(json.dumps({"shards": SHARDS, "db_artifact": "backend-db-100-1",
                                         "db_recipe": "migrated-db-v3-x", **changes}))

    def capacity(self, maximum="3", own=str(GCE), gce_workers=None):
        env = {"GITHUB_REPOSITORY": REPO, "GITHUB_RUN_ID": own, "PLAN": str(self.plan), "MAX": maximum}
        if gce_workers is not None:
            env["GCE_PYTEST_WORKERS"] = gce_workers
        return route.capacity(self.api, env, say=silent)

    def test_a_group_that_fits_goes_with_its_exact_plan(self):
        self.assertEqual(self.capacity(), {"go": "true", "shards": SHARDS, "db_artifact": "backend-db-100-1",
                                           "db_recipe": "migrated-db-v3-x", "pytest_workers": "0"})
        # Two listings, no run's jobs.
        self.assertEqual(len(self.api.gets), 2)

    def test_pytest_workers_forwarded_and_overridable_per_pool(self):
        self.write(pytest_workers="4")
        self.assertEqual(self.capacity()["pytest_workers"], "4")
        self.assertEqual(self.capacity(gce_workers="3")["pytest_workers"], "3")
        self.assertEqual(self.capacity(gce_workers="0")["pytest_workers"], "0")
        self.assertEqual(self.capacity(gce_workers="1")["pytest_workers"], "0")
        self.assertEqual(self.capacity(gce_workers="15")["pytest_workers"], "0")
        self.assertEqual(self.capacity(gce_workers="bad")["pytest_workers"], "0")
        self.write(pytest_workers="1")
        self.assertEqual(self.capacity()["pytest_workers"], "0")

    def test_unset_or_invalid_capacity_takes_nothing(self):
        for maximum in ("", "0", "x", "301", "-1", "2.5"):
            with self.subTest(maximum=maximum):
                self.assertEqual(self.capacity(maximum)["go"], "false")
        self.assertEqual(self.capacity("2")["go"], "false")  # 3 shards

    def test_every_other_unfinished_gce_run_holds_a_whole_group(self):
        # One older queued and one older in progress (this run is not counted):
        # 2 x 42 shards in use, so this 3-shard group needs 87.
        self.listing("queued", [{"id": GCE - 2}])
        self.listing("in_progress", [{"id": GCE}, {"id": GCE - 1}])
        self.assertEqual(self.capacity("86")["go"], "false")
        self.assertEqual(self.capacity("87")["go"], "true")
        # More runs than one page lists: unlisted entries fail closed.
        self.listing("queued", [{"id": GCE - 2}], total=150)
        self.assertEqual(self.capacity("300")["go"], "false")

    def test_simultaneous_runs_oldest_wins_without_mutual_cancellation(self):
        # Ten simultaneous dispatches (GCE .. GCE+9) competing for one 42-shard
        # slot: the oldest run (GCE) ignores newer runs and claims the pool,
        # while every newer run counts older active runs and stays hosted.
        runs = [{"id": GCE + i} for i in range(10)]
        self.listing("queued", [])
        self.listing("in_progress", runs)
        self.assertEqual(self.capacity("42", own=str(GCE))["go"], "true")
        for i in range(1, 10):
            with self.subTest(run_id=GCE + i):
                self.assertEqual(self.capacity("42", own=str(GCE + i))["go"], "false")

    def test_run_listed_in_both_queued_and_in_progress_counted_once(self):
        # An older run transitioning between queued and in_progress is
        # deduplicated by id (1 x 42 shards, not 2 x 42).
        self.listing("queued", [{"id": GCE - 1}])
        self.listing("in_progress", [{"id": GCE - 1}, {"id": GCE}])
        self.assertEqual(self.capacity("44")["go"], "false")
        self.assertEqual(self.capacity("45")["go"], "true")

    def test_unparseable_run_id_fails_closed(self):
        self.listing("queued", [{"id": "bad"}])
        self.listing("in_progress", [{"id": GCE}])
        self.assertEqual(self.capacity("44")["go"], "false")
        self.assertEqual(self.capacity("42", own="bad")["go"], "false")

    def test_any_doubt_takes_nothing(self):
        self.api.answers[f"{RUNS}?status=queued&per_page=100"] = route.ApiError("HTTP 502")
        self.assertEqual(self.capacity("300")["go"], "false")
        self.api.answers[f"{RUNS}?status=queued&per_page=100"] = {"workflow_runs": []}
        self.assertEqual(self.capacity("300")["go"], "false")
        self.listing("queued", [])
        for changes in (
            {"shards": "[]"},
            {"db_artifact": "other"},
            {"db_recipe": "a b"},
            {"db_artifact": 1},
            {"pytest_workers": "15"},
            {"pytest_workers": 4},
        ):
            with self.subTest(changes=changes):
                self.write(**changes)
                self.assertEqual(self.capacity("300"),
                                 {"go": "false", "shards": "", "db_artifact": "", "db_recipe": "",
                                  "pytest_workers": "0"})
        self.plan.unlink()
        self.assertEqual(self.capacity("300")["go"], "false")


class PickupTest(Case):
    def setUp(self):
        super().setUp()
        self.api.post_status = 202  # POST .../cancel answers 202 Accepted

    def pickup(self, **env):
        values = {"GITHUB_REPOSITORY": REPO, "GITHUB_RUN_ID": str(GCE), "PARENT_RUN_ID": str(PARENT),
                  "PARENT_RUN_ATTEMPT": "1", "PICKUP_TIMEOUT_MIN": "", **env}
        return route.pickup(self.api, values, now=self.clock.now, sleep=self.clock.sleep, say=self.say)

    def parent_jobs(self, watchdog_at):
        """The parent attempt's jobs; `watchdog_at(at)` is its watchdog job
        (or an exception, or None for not listed yet)."""
        def answer(at):
            found = watchdog_at(at)
            if isinstance(found, Exception):
                return found
            return {"jobs": [job("backend / plan", "completed", "gh", "success")] + ([found] if found else [])}
        self.api.answers[PARENT_JOBS] = answer

    def bounds(self, limit=10):
        budget, stop = route.pickup_bounds(limit)
        return timedelta(seconds=budget), timedelta(seconds=stop)

    def test_it_follows_the_watchdogs_gce_verdict_and_cancels_nothing(self):
        decided = START + timedelta(minutes=12)
        self.parent_jobs(lambda at: watchdog() if at >= decided else watchdog("in_progress", marker=None))
        self.assertEqual(self.pickup(), "gce")
        self.assertEqual(self.api.posts, [])
        self.assertLessEqual(self.clock.at - decided, LONGEST["pickup"])
        self.assertEqual({p.split("?")[0] for p in self.api.gets}, {PARENT_JOBS})

    def test_it_follows_a_hosted_verdict_by_cancelling_this_run(self):
        # Hosted: the marker step skipped, or the watchdog failed, timed out or
        # was cancelled. Every one cancels this run, and only this run.
        decided = START + timedelta(minutes=3)
        for verdict in (watchdog(marker="skipped"), watchdog(marker=None), watchdog("completed", "failure", "skipped"),
                        watchdog("completed", "cancelled", None), watchdog("completed", "cancelled", "success")):
            self.clock.at, self.api.posts[:] = START, []
            self.parent_jobs(lambda at, v=verdict: v if at >= decided else watchdog("in_progress", marker=None))
            with self.subTest(verdict=verdict):
                self.assertEqual(self.pickup(), "cancelled")
                self.assertEqual(self.api.posts, [(CANCEL, None)])
                self.assertLessEqual(self.clock.at - decided, LONGEST["pickup"])

    def test_a_running_watchdog_is_waited_for_past_the_budget(self):
        # The one decider is running: pickup never cancels on its own clock
        # then, so it cannot cancel shards the watchdog is about to choose.
        budget, stop = self.bounds()
        decided = START + budget + timedelta(minutes=10)
        self.parent_jobs(lambda at: watchdog() if at >= decided else watchdog("in_progress", marker=None))
        self.assertEqual(self.pickup(), "gce")
        self.assertEqual(self.api.posts, [])
        self.assertLess(decided, START + stop)

    def test_a_watchdog_that_never_starts_cancels_after_the_budget(self):
        budget, _ = self.bounds()
        for case, found in (("queued", lambda at: watchdog("queued", marker=None)),
                            ("not listed", lambda at: None),
                            ("unreadable", lambda at: route.ApiError("HTTP 502"))):
            self.clock.at, self.api.posts[:], self.said = START, [], []
            self.parent_jobs(found)
            with self.subTest(case=case):
                self.assertEqual(self.pickup(), "cancelled")
                self.assertEqual(self.api.posts, [(CANCEL, None)])
                self.assertGreater(self.clock.at - START, budget)
                self.assertLessEqual(self.clock.at - START, budget + LONGEST["pickup"])

    def test_a_stopped_read_cancels_at_once(self):
        # 403/429: no more reads, never a wait for the reset.
        for error in (route.RateLimited("GET /x: rate-limited (HTTP 429, resets in 120 s)", 120),
                      route.Stopped("GET /x: refused (HTTP 403)")):
            self.clock.at, self.api.posts[:] = START, []
            self.parent_jobs(lambda at, e=error: e)
            with self.subTest(error=str(error)):
                self.assertEqual(self.pickup(), "cancelled")
                self.assertEqual(self.api.posts, [(CANCEL, None)])
                self.assertEqual(self.clock.at - START, timedelta(seconds=route.SCHEDULES["pickup"][0]))

    def test_the_budget_follows_the_pickup_timeout(self):
        budget, _ = self.bounds(2)
        self.parent_jobs(lambda at: watchdog("queued", marker=None))
        self.assertEqual(self.pickup(PICKUP_TIMEOUT_MIN="2"), "cancelled")
        self.assertLessEqual(self.clock.at - START, budget + LONGEST["pickup"])

    def test_a_watchdog_still_running_at_the_stop_is_cancelled_then(self):
        _, stop = self.bounds()
        self.parent_jobs(lambda at: watchdog("in_progress", marker=None))
        self.assertEqual(self.pickup(), "cancelled")
        # Its last read is at the stop itself.
        self.assertEqual(self.clock.at - START, stop)

    def test_failed_reads_keep_the_last_state_read(self):
        # Seen running, then unreadable past the budget: still waited for
        # (the last read showed it running), until the stop.
        _, stop = self.bounds()
        self.parent_jobs(lambda at: watchdog("in_progress", marker=None) if at < START + timedelta(minutes=5)
                         else route.ApiError("HTTP 502"))
        self.assertEqual(self.pickup(), "cancelled")
        self.assertEqual(self.clock.at - START, stop)

    def test_it_needs_a_valid_run_and_parent(self):
        for env in ({"PARENT_RUN_ID": ""}, {"PARENT_RUN_ATTEMPT": "0"}, {"GITHUB_RUN_ID": "x"}):
            with self.subTest(env=env), self.assertRaises(ValueError):
                self.pickup(**env)
        self.assertEqual((self.api.gets, self.api.posts), ([], []))

    def test_a_cancel_already_in_progress_is_accepted_and_a_refused_one_fails(self):
        self.parent_jobs(lambda at: watchdog(marker="skipped"))
        self.api.post_status = 409
        self.assertEqual(self.pickup(), "cancelled")
        self.api.post_status = 403
        with self.assertRaises(route.ApiError):
            self.pickup()
        self.api.post_status = route.Stopped("POST x: refused (HTTP 403)")
        with self.assertRaises(route.Stopped):
            self.pickup()

    def test_pickup_reads_to_its_stop_inside_its_call_cap_at_the_maximum_timeout(self):
        # At the maximum timeout (a configured 30 is cut to it) its whole
        # schedule fits the cap: it reads up to its stop, then cancels with
        # the calls it kept, never on a spent budget.
        for value in (str(route.MAX_PICKUP_MINUTES), "30"):
            self.clock.at, self.api.posts[:], self.said = START, [], []
            self.api.cap, self.api.counted, self.api.seen = route.CALL_CAPS["pickup"], 0, {}
            self.parent_jobs(lambda at: {**watchdog("in_progress", marker=None), "updated_at": iso(at)})
            with self.subTest(timeout=value):
                self.assertEqual(self.pickup(PICKUP_TIMEOUT_MIN=value), "cancelled")
                self.assertEqual(self.api.posts, [(CANCEL, None)])
                self.assertEqual(self.clock.at - START, self.bounds(route.MAX_PICKUP_MINUTES)[1])
                self.assertLessEqual(self.api.counted, route.CALL_CAPS["pickup"])
                self.assertFalse(any("budget is spent" in line for line in self.said))
                self.assertTrue(any("did not decide within its own bound" in line for line in self.said))

    def test_a_gce_verdict_just_before_the_stop_is_followed(self):
        # The watchdog decides gce after pickup's second-to-last read and
        # before its stop: the read at the stop sees it, so nothing is
        # cancelled (before the timeout was capped, a spent cap cancelled
        # blind here).
        self.api.cap = route.CALL_CAPS["pickup"]
        _, stop = self.bounds(route.MAX_PICKUP_MINUTES)
        offsets = route.poll_offsets(stop.total_seconds(), *route.SCHEDULES["pickup"], last=True)
        decided = START + timedelta(seconds=(offsets[-2] + offsets[-1]) / 2)
        self.parent_jobs(lambda at: watchdog() if at >= decided
                         else {**watchdog("in_progress", marker=None), "updated_at": iso(at)})
        self.assertEqual(self.pickup(PICKUP_TIMEOUT_MIN=str(route.MAX_PICKUP_MINUTES)), "gce")
        self.assertEqual(self.api.posts, [])
        self.assertEqual(self.clock.at - START, stop)

    def test_a_listing_longer_than_one_page_per_read_still_leaves_the_cancel(self):
        # Every read pages on (100 jobs a page): the reads stop at the calls
        # kept for the cancel (Api.reserve), and the cancel is still sent.
        self.api.cap = route.CALL_CAPS["pickup"]
        self.api.answers[PARENT_JOBS] = lambda at: {"jobs": [job("backend / other", "completed", "gh", "success")] * 99
                                                    + [watchdog("in_progress", marker=None)]}
        self.assertEqual(self.pickup(), "cancelled")
        self.assertEqual(self.api.posts, [(CANCEL, None)])
        self.assertEqual(self.api.counted, route.CALL_CAPS["pickup"] - route.CANCEL_TRIES + 1)
        self.assertTrue(any("budget of" in line and "is spent" in line for line in self.said))

    def test_the_bounds_fit_the_jobs_backstops(self):
        # pickup waits for a watchdog that is running, so its stop must cover
        # the watchdog's own bound; both job timeouts must cover the scripts.
        for limit in (1, route.DEFAULT_PICKUP_MINUTES, route.MAX_PICKUP_MINUTES):
            budget, stop = route.pickup_bounds(limit)
            cap = route.watch_seconds(limit)
            with self.subTest(limit=limit):
                self.assertGreater(budget, limit * 60)
                self.assertGreaterEqual(stop - budget, cap)
                # The last read is at the stop itself.
                self.assertEqual(route.poll_offsets(stop, *route.SCHEDULES["pickup"], last=True)[-1], stop)
        workflows = SCRIPTS.parent / "workflows"
        gce = (workflows / "backend-queue-gce.yml").read_text().split("\n  pickup:\n", 1)[1]
        pickup_timeout = int(re.search(r"(?m)^    timeout-minutes: ([0-9]+)$", gce)[1])
        _, stop = route.pickup_bounds(route.MAX_PICKUP_MINUTES)
        self.assertGreater(pickup_timeout * 60, stop + route.CANCEL_TRIES * 10 + 60)
        ci = (workflows / "backend-ci.yml").read_text().split("\n  gce:\n", 1)[1].split("\n  gce-result:\n", 1)[0]
        watchdog_timeout = int(re.search(r"(?m)^    timeout-minutes: ([0-9]+)$", ci)[1])
        self.assertGreater(watchdog_timeout, route.MAX_PICKUP_MINUTES + route.WATCHDOG_EXTRA_MINUTES)

    def test_the_write_token_jobs_check_out_at_a_pinned_sha(self):
        # The route and pickup jobs hold actions: write and run the checked-out
        # script, so their checkout is pinned to a full commit SHA.
        pin = "      - uses: actions/checkout@3d3c42e5aac5ba805825da76410c181273ba90b1 # v7.0.1\n"
        workflows = SCRIPTS.parent / "workflows"
        queue = (workflows / "backend-queue-ci.yml").read_text()
        gce = (workflows / "backend-queue-gce.yml").read_text()
        jobs = {"route": queue.split("\n  route:\n", 1)[1].split("\n  backend:\n", 1)[0],
                "pickup": gce.split("\n  pickup:\n", 1)[1].split("\n  merge-records:\n", 1)[0]}
        for name, text in jobs.items():
            with self.subTest(job=name):
                self.assertIn("      actions: write", text)
                self.assertEqual(text.count("actions/checkout@"), 1)
                self.assertIn(pin, text)
        # Route runs the landed dev tip (merge_group.base_ref), never the
        # group's own head and never base_sha (under HEADGREEN the unlanded
        # entry ahead, whose pull requests are this group's members too): no
        # queued pull request can change the fork check through
        # .github/scripts (gce_route.py, "Trusted code"). Sparse
        # .github/scripts only, no credentials, and its one other step runs
        # only the checked-out script: no other action, no other command, no
        # other key (the whole step is compared). An edit to the workflow
        # file itself is not covered here, and pickup (GCE run, dispatched
        # onto the queue branch) still runs the group's own checkout:
        # gce_route.py, "Residual".
        steps = re.split(r"(?m)^      - ", jobs["route"].split("\n    steps:\n", 1)[1])
        self.assertEqual(steps[0], "")
        self.assertEqual(len(steps), 3)
        checkout, run = steps[1], steps[2]
        self.assertEqual(checkout, pin[len("      - "):]
                         + "        with:\n"
                         + "          ref: ${{ github.event.merge_group.base_ref }}\n"
                         + "          persist-credentials: false\n"
                         + "          sparse-checkout: .github/scripts\n")
        self.assertEqual(jobs["route"].count("ref:"), 1)
        self.assertEqual(jobs["route"].count("uses:"), 1)
        self.assertEqual(jobs["route"].count("run:"), 1)
        self.assertNotIn("working-directory", jobs["route"])
        self.assertEqual(run.rstrip("\n"),
                         "id: route\n"
                         "        name: Dispatch the GCE shard run (any error keeps hosted)\n"
                         "        env:\n"
                         "          GH_TOKEN: ${{ github.token }}\n"
                         "          MODE: ${{ vars.BACKEND_QUEUE_RUNNER }}\n"
                         "          THRESHOLD: ${{ vars.OVERFLOW_QUEUED_THRESHOLD }}\n"
                         "          MAX: ${{ vars.GCE_MAX_CONCURRENT }}\n"
                         "          KILL_PCT: ${{ vars.GCE_PREEMPT_KILL_PCT }}\n"
                         "        run: python3 -I .github/scripts/gce_route.py route")

    @staticmethod
    def job_permissions(job):
        """A job's `permissions:` block as {scope: level}, comments dropped."""
        block = job.split("\n    permissions:\n", 1)[1]
        found = {}
        for line in block.split("\n"):
            if not line.startswith("      ") or line.startswith("       "):
                break
            scope, _, level = line.strip().partition(":")
            found[scope] = level.split("#", 1)[0].strip()
        return found

    def test_the_route_job_holds_exactly_its_three_permissions(self):
        # actions: write for the one dispatch; pull-requests: read because
        # fork_check reads pulls/N for every member (GitHub may refuse it
        # without the scope); contents: read for the dev-tip checkout. Nothing
        # else (gcp-runners README, C5 go/no-go).
        queue = (SCRIPTS.parent / "workflows/backend-queue-ci.yml").read_text()
        job = queue.split("\n  route:\n", 1)[1].split("\n  backend:\n", 1)[0]
        self.assertEqual(self.job_permissions(job),
                         {"contents": "read", "actions": "write", "pull-requests": "read"})

    def test_the_route_job_timeout_covers_the_scripts_worst_case(self):
        # Every counted call at Api.send's per-socket-operation timeout
        # (REQUEST_TIMEOUT_SECONDS), plus LEDGER_READS ledger archive fetches
        # at Api.download's (DOWNLOAD_TIMEOUT_SECONDS). Not a wall-clock bound
        # (a trickling response or slow DNS can take longer; the job timeout
        # then fails closed, hosted); the ~90 s left at 12 minutes is
        # deliberate headroom for the checkout.
        queue = (SCRIPTS.parent / "workflows/backend-queue-ci.yml").read_text()
        job = queue.split("\n  route:\n", 1)[1].split("\n  backend:\n", 1)[0]
        minutes = int(re.search(r"(?m)^    timeout-minutes: ([0-9]+)$", job)[1])
        self.assertGreaterEqual(minutes * 60, route.CALL_CAPS["route"] * route.REQUEST_TIMEOUT_SECONDS
                                + route.LEDGER_READS * route.DOWNLOAD_TIMEOUT_SECONDS)

    def test_the_route_and_relay_jobs_take_dev_queue_groups_only(self):
        # Only dev has a merge queue; a future main queue needs its own review.
        workflows = SCRIPTS.parent / "workflows"
        queue = (workflows / "backend-queue-ci.yml").read_text()
        job = queue.split("\n  route:\n", 1)[1].split("\n  backend:\n", 1)[0]
        self.assertIn("      github.event.merge_group.base_ref == 'refs/heads/dev'\n", job)
        self.assertNotIn("refs/heads/main", job)
        gce = (workflows / "backend-queue-gce.yml").read_text()
        relay = gce.split("\n  relay:\n", 1)[1].split("\n  backend:\n", 1)[0]
        self.assertIn("    if: github.repository == 'future-agi/future-agi' && "
                      "startsWith(github.ref, 'refs/heads/gh-readonly-queue/dev/')\n", relay)


class RaceTest(Case):
    """The partly-closed races, each reproduced in its own ordering."""

    def test_race_cancel_vs_watchdog_start(self):
        # 1. Pickup's budget passes with the watchdog not started (queued
        #    behind busy hosted runners): pickup cancels its run and says the
        #    race window opens.
        self.api.post_status = 202
        self.api.answers[PARENT_JOBS] = {"jobs": [job("backend / plan", "completed", "gh", "success"),
                                                  watchdog("queued", marker=None)]}
        env = {"GITHUB_REPOSITORY": REPO, "GITHUB_RUN_ID": str(GCE), "PARENT_RUN_ID": str(PARENT),
               "PARENT_RUN_ATTEMPT": "1", "PICKUP_TIMEOUT_MIN": ""}
        self.assertEqual(route.pickup(self.api, env, now=self.clock.now, sleep=self.clock.sleep, say=self.say),
                         "cancelled")
        self.assertEqual(self.api.posts, [(CANCEL, None)])
        self.assertTrue(any(f"race {route.RACE_CANCEL} window opens" in line for line in self.said))
        # 2. The watchdog starts before that cancel lands: every shard still
        #    shows a runner, but the GCE run's pickup job has finished. It
        #    chooses hosted and names the race (never gce beside a cancelled run).
        self.said = []
        self.api.answers[RUNS] = {"workflow_runs": [gce_run()]}
        self.api.answers[GCE_JOBS] = {"jobs": [running(n) for n in NAMES]
                                      + [job("pickup", "completed", "gh", "success")]}
        found = route.watch(self.api, {"GITHUB_REPOSITORY": REPO, "GITHUB_SHA": SHA, "GITHUB_RUN_ID": str(PARENT),
                                       "GITHUB_RUN_ATTEMPT": "1", "SHARDS": SHARDS, "PICKUP_TIMEOUT_MIN": ""},
                            now=self.clock.now, sleep=self.clock.sleep, say=self.say)
        self.assertEqual(found["leg"], "hosted")
        named = [line for line in self.said if f"race {route.RACE_CANCEL}" in line]
        self.assertEqual(len(named), 2)  # the warning, then the decision line
        self.assertTrue(named[0].startswith("::warning title=GCE watchdog::"))
        # The same listing with pickup still running (it follows the watchdog):
        # no race, the pool.
        self.said = []
        self.api.answers[GCE_JOBS] = {"jobs": [running(n) for n in NAMES] + [running("pickup", "gh")]}
        found = route.watch(self.api, {"GITHUB_REPOSITORY": REPO, "GITHUB_SHA": SHA, "GITHUB_RUN_ID": str(PARENT),
                                       "GITHUB_RUN_ATTEMPT": "1", "SHARDS": SHARDS, "PICKUP_TIMEOUT_MIN": ""},
                            now=self.clock.now, sleep=self.clock.sleep, say=self.say)
        self.assertEqual(found["leg"], "gce")
        self.assertFalse(any("race" in line for line in self.said))

    def test_race_cancel_vs_watchdog_start_bites_and_is_named_in_the_merge_group_run(self):
        # The window left open: pickup's own-deadline cancel request is sent,
        # but its job is not listed as finished yet when the watchdog reads
        # every shard picked up. 1. The watchdog chooses gce.
        self.api.answers[RUNS] = {"workflow_runs": [gce_run()]}
        self.api.answers[GCE_JOBS] = {"jobs": [running(n) for n in NAMES] + [running("pickup", "gh")]}
        found = route.watch(self.api, {"GITHUB_REPOSITORY": REPO, "GITHUB_SHA": SHA, "GITHUB_RUN_ID": str(PARENT),
                                       "GITHUB_RUN_ATTEMPT": "1", "SHARDS": SHARDS, "PICKUP_TIMEOUT_MIN": ""},
                            now=self.clock.now, sleep=self.clock.sleep, say=self.say)
        self.assertEqual(found["leg"], "gce")
        # 2. The cancel lands: the shards end cancelled, pickup finished
        # within RACE_TOLERANCE_SECONDS of them (CONSTRUCTED timestamps, to
        # be replaced from a recorded payload in the canary). The result
        # reader, in the merge group's run, names the race.
        self.said = []
        landed = START + timedelta(minutes=33)
        self.api.answers[GCE_JOBS] = {"jobs": [
            {**job(n, "completed", "fagi-11-81", "cancelled"), "completed_at": iso(landed)} for n in NAMES] + [
            {**job("pickup", "completed", "gh", "success"), "completed_at": iso(landed)},
            merged("completed", "skipped")]}
        outcomes, rerun, _ = route.result(self.api, {"GITHUB_REPOSITORY": REPO, "SHARDS": SHARDS,
                                                     "GCE_RUN_ID": str(GCE), "LEG": "gce"},
                                          now=self.clock.now, sleep=self.clock.sleep, say=self.say)
        self.assertEqual((outcomes, rerun), (dict.fromkeys(KEYS, "none"), []))
        named = [line for line in self.said if f"race {route.RACE_CANCEL}" in line]
        self.assertEqual(len(named), 1)
        self.assertTrue(named[0].startswith("::warning title=GCE shard results::"))
        self.assertIn(", ".join(sorted(KEYS)), named[0])
        # After a fallback (hosted leg) "none" is expected: no race named.
        self.said = []
        route.result(self.api, {"GITHUB_REPOSITORY": REPO, "SHARDS": SHARDS, "GCE_RUN_ID": str(GCE), "LEG": "hosted"},
                     now=self.clock.now, sleep=self.clock.sleep, say=self.say)
        self.assertFalse(any("race" in line for line in self.said))

    def test_the_race_tolerates_pickup_finishing_shortly_before_the_shards(self):
        # CONSTRUCTED timestamps: replace them from a recorded payload of the
        # race in the canary. Pickup ends seconds after sending its cancel;
        # pool shards take a while to finish cancelling. Pickup finished at
        # most RACE_TOLERANCE_SECONDS before the latest "none" shard (or
        # after it): the race. One second more: the neutral line.
        self.assertEqual(route.RACE_TOLERANCE_SECONDS, 5 * 60)
        picked = START + timedelta(minutes=33)
        for gap, race in ((-60, True), (0, True), (route.RACE_TOLERANCE_SECONDS, True),
                          (route.RACE_TOLERANCE_SECONDS + 1, False)):
            latest = picked + timedelta(seconds=gap)
            self.said = []
            self.api.answers[GCE_JOBS] = {"jobs": [
                {**job(NAMES[0], "completed", "fagi-11-81", "cancelled"), "completed_at": iso(picked)},
                {**job(NAMES[1], "completed", "fagi-11-82", "cancelled"), "completed_at": iso(latest)},
                passed(NAMES[2]),
                {**job("pickup", "completed", "gh", "success"), "completed_at": iso(picked)},
                merged("completed", "skipped")]}
            with self.subTest(gap=gap):
                route.result(self.api, {"GITHUB_REPOSITORY": REPO, "SHARDS": SHARDS, "GCE_RUN_ID": str(GCE),
                                        "LEG": "gce"}, now=self.clock.now, sleep=self.clock.sleep, say=self.say)
                named = [line for line in self.said if f"race {route.RACE_CANCEL}" in line]
                neutral = [line for line in self.said
                           if "cancelled or timed out after the watchdog chose the pool" in line]
                self.assertEqual((len(named), len(neutral)), (1, 0) if race else (0, 1))

    def test_a_shard_cancelled_long_after_pickup_finished_is_not_the_race(self):
        # Pickup followed the watchdog's gce verdict and finished at minute
        # 12; a shard was cancelled (or timed out) at minute 40, far past
        # RACE_TOLERANCE_SECONDS. Its "none" is not pickup's cancel: no race
        # is named, a neutral line is. (CONSTRUCTED timestamps.)
        finished, cancelled = START + timedelta(minutes=12), START + timedelta(minutes=40)
        self.api.answers[GCE_JOBS] = {"jobs": [
            passed(NAMES[0]), passed(NAMES[1]),
            {**job(NAMES[2], "completed", "fagi-11-83", "cancelled"), "completed_at": iso(cancelled)},
            {**job("pickup", "completed", "gh", "success"), "completed_at": iso(finished)}, merged()]}
        outcomes, rerun, _ = route.result(self.api, {"GITHUB_REPOSITORY": REPO, "SHARDS": SHARDS,
                                                     "GCE_RUN_ID": str(GCE), "LEG": "gce"},
                                          now=self.clock.now, sleep=self.clock.sleep, say=self.say)
        self.assertEqual(outcomes["agentic_eval/1"], "none")
        self.assertFalse(any("race" in line for line in self.said))
        neutral = [line for line in self.said if "cancelled or timed out after the watchdog chose the pool" in line]
        self.assertEqual(len(neutral), 1)
        self.assertIn("agentic_eval/1", neutral[0])
        # Unreadable times are never taken as the race either.
        self.said = []
        self.api.answers[GCE_JOBS] = {"jobs": [
            passed(NAMES[0]), passed(NAMES[1]), job(NAMES[2], "completed", "fagi-11-83", "cancelled"),
            {**job("pickup", "completed", "gh", "success"), "completed_at": iso(cancelled)}, merged()]}
        route.result(self.api, {"GITHUB_REPOSITORY": REPO, "SHARDS": SHARDS, "GCE_RUN_ID": str(GCE), "LEG": "gce"},
                     now=self.clock.now, sleep=self.clock.sleep, say=self.say)
        self.assertFalse(any("race" in line for line in self.said))
        self.assertTrue(any("cancelled or timed out after the watchdog chose the pool" in line for line in self.said))
        # A time without a UTC offset, on pickup or on the shard, is
        # unreadable too: the neutral line, never a TypeError out of result().
        naive = cancelled.strftime("%Y-%m-%dT%H:%M:%S")
        for shard_at, pickup_at in ((naive, iso(cancelled)), (iso(cancelled), naive)):
            self.said = []
            self.api.answers[GCE_JOBS] = {"jobs": [
                passed(NAMES[0]), passed(NAMES[1]),
                {**job(NAMES[2], "completed", "fagi-11-83", "cancelled"), "completed_at": shard_at},
                {**job("pickup", "completed", "gh", "success"), "completed_at": pickup_at}, merged()]}
            with self.subTest(shard_at=shard_at, pickup_at=pickup_at):
                outcomes, _, _ = route.result(self.api, {"GITHUB_REPOSITORY": REPO, "SHARDS": SHARDS,
                                                         "GCE_RUN_ID": str(GCE), "LEG": "gce"},
                                              now=self.clock.now, sleep=self.clock.sleep, say=self.say)
                self.assertEqual(outcomes["agentic_eval/1"], "none")
                self.assertFalse(any("race" in line for line in self.said))
                self.assertTrue(any("cancelled or timed out after the watchdog chose the pool" in line
                                    for line in self.said))


class LedgerTest(Case):
    def setUp(self):
        super().setUp()
        self.dir = pathlib.Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.api.answers[ARTIFACTS] = {"artifacts": []}

    def env(self, outcomes, **changes):
        return {"GITHUB_REPOSITORY": REPO, "GITHUB_RUN_ID": str(PARENT), "GITHUB_RUN_ATTEMPT": "1",
                "SHARDS_RESULT": json.dumps(outcomes), "LEDGER": str(self.dir / "ledger" / "ledger.json"),
                "GITHUB_STEP_SUMMARY": str(self.dir / "summary"), "RESULT_OUTCOME": "success", "SHARDS": SHARDS,
                **changes}

    def ledger(self, outcomes, **changes):
        records = route.ledger(self.api, self.env(outcomes, **changes), now=self.clock.now, say=self.say)
        written = json.loads((self.dir / "ledger" / "ledger.json").read_text())
        self.assertEqual(written, {"schema": 1, "groups": records})
        return records

    def test_this_group_is_added_to_the_newest_ledgers(self):
        earlier = {f"{PARENT - 1}/1": record(START - timedelta(hours=30), 42, 2),
                   f"{PARENT - 9}/1": record(START - timedelta(days=8), 42, 42)}
        self.api.answers[ARTIFACTS] = {"artifacts": [ledger_artifact(1, START)]}
        self.api.answers[f"{ARTIFACTS}/1/zip"] = ledger_zip(earlier)
        records = self.ledger({"main/1": "success", "main/2": "preempted", "agentic_eval/1": "success"})
        # Kept for a week; this group's record added.
        self.assertEqual(records, {f"{PARENT - 1}/1": earlier[f"{PARENT - 1}/1"],
                                   f"{PARENT}/1": record(START, 3, 1)})
        text = (self.dir / "summary").read_text()
        self.assertIn("| Day (UTC) | Routed shards | Preempted | Preempted late | Unfinished | Unknown | Lost rate |",
                      text)
        self.assertIn("| 2026-12-04 | 42 | 2 | 0 | 0 | 0 | 4.8% |", text)
        self.assertIn("| 2026-12-05 | 3 | 1 | 0 | 0 | 0 | 33.3% |", text)
        self.assertIn("This group: 1 preempted (0 late) and 0 unfinished, of 3 shards. Trailing 24 h: 1 of 3 lost.",
                      text)
        # The archive route reads back is the file the workflow uploads.
        raw = io.BytesIO()
        with zipfile.ZipFile(raw, "w") as archive:
            archive.write(self.dir / "ledger" / "ledger.json", route.LEDGER_FILE)
        self.assertEqual(route.ledger_records(raw.getvalue()), records)

    def test_an_unreadable_ledger_marks_the_history_lost(self):
        self.api.answers[ARTIFACTS] = route.ApiError("HTTP 502")
        records = self.ledger({"main/1": "success"})
        self.assertEqual(records, {f"{PARENT}/1": record(START, 1, 0, history_lost=True)})
        text = (self.dir / "summary").read_text()
        self.assertIn("(the preemption ledger lost history: routing stops)", text)
        # Out of the day's routed count, into Unknown: the day's rate is unknown.
        self.assertIn("| 2026-12-05 | 0 | 0 | 0 | 0 | 1 | unknown |", text)
        self.assertEqual(route.trailing(records, START), (1, 0, "the preemption ledger lost history"))

    def test_earlier_ledgers_routing_more_than_the_pool_can_take_lose_the_history(self):
        # Their trailing 24 h hold more routed shards than max_routed_24h of
        # this pool (GCE_MAX_CONCURRENT 42: 6,048): this group's record marks
        # the history lost (routing stops for 24 h). The records are kept.
        full = route.max_routed_24h(42) // route.MAX_CONCURRENT + 1
        earlier = {f"{PARENT - 1 - n}/1": record(START - timedelta(minutes=50 * n), route.MAX_CONCURRENT, 0)
                   for n in range(full)}
        self.api.answers[ARTIFACTS] = {"artifacts": [ledger_artifact(1, START)]}
        self.api.answers[f"{ARTIFACTS}/1/zip"] = ledger_zip(earlier)
        records = self.ledger({"main/1": "success"}, MAX="42")
        self.assertEqual(records, {**earlier, f"{PARENT}/1": record(START, 1, 0, history_lost=True)})
        self.assertTrue(any("more than the pool's 6048" in line for line in self.said))
        self.assertTrue(route.trailing(records, START)[2])  # the rate is unknown: routing stops
        # A pool of 300 (or MAX unset) could have routed them: nothing lost.
        records = self.ledger({"main/1": "success"})
        self.assertNotIn("history_lost", records[f"{PARENT}/1"])

    def test_unknown_records_stay_out_of_the_days_routed_count(self):
        # One day with a known group and a group whose outcomes are unknown:
        # the known one's shards count, the unknown one's go to Unknown, and
        # the day's lost rate is unknown. A day without one keeps its rate.
        days = route.daily({
            f"{PARENT - 3}/1": record(START - timedelta(days=1), 42, 3, preempted_late=1, unfinished=1),
            f"{PARENT - 2}/1": record(START - timedelta(hours=2), 42, 2, unfinished=1),
            f"{PARENT - 1}/1": record(START - timedelta(hours=1), 42, 0, outcome_unknown=True),
        })
        self.assertEqual(days, [("2026-12-04", 42, 3, 1, 1, 0), ("2026-12-05", 42, 2, 0, 1, 42)])
        self.assertEqual(route.lost_rate(*days[0][1:3], days[0][4], days[0][5]), "9.5%")
        self.assertEqual(route.lost_rate(*days[1][1:3], days[1][4], days[1][5]), "unknown")

    def test_late_preempted_shards_are_recorded_and_shown(self):
        # The result reader's "late" output: of the preempted shards, those
        # that finished past the rerun bound, so were not re-run (red).
        records = self.ledger({"main/1": "success", "main/2": "preempted", "agentic_eval/1": "preempted"},
                              PREEMPTED_LATE='["main/2"]')
        self.assertEqual(records[f"{PARENT}/1"], record(START, 3, 2, preempted_late=1))
        text = (self.dir / "summary").read_text()
        self.assertIn("| 2026-12-05 | 3 | 2 | 1 | 0 | 0 | 66.7% |", text)
        self.assertIn("This group: 2 preempted (1 late) and 0 unfinished, of 3 shards.", text)
        # Read back: a late count above the preempted one is refused.
        self.assertEqual(route.ledger_records(ledger_zip(records)), records)
        with self.assertRaises(route.ApiError):
            route.ledger_records(ledger_zip({f"{PARENT}/1": record(START, 3, 1, preempted_late=2)}))
        # Late keys must be preempted shards of this group, each once.
        for late in ('["main/1"]', '["main/2", "main/2"]', '["x/1"]', '{"main/2": 1}', "3"):
            with self.subTest(late=late), self.assertRaises(ValueError):
                route.ledger(self.api, self.env({"main/1": "success", "main/2": "preempted"}, PREEMPTED_LATE=late),
                             now=self.clock.now, say=silent)

    def test_shards_still_running_at_the_result_readers_end_are_unfinished(self):
        # On the pool leg a shard still "running" when the result reader's
        # budget ended is most likely a lost runner GitHub had not failed
        # yet: it counts toward the kill rate with the preempted ones.
        records = self.ledger({"main/1": "success", "main/2": "running", "agentic_eval/1": "preempted"})
        self.assertEqual(records[f"{PARENT}/1"], record(START, 3, 1, unfinished=1))
        self.assertEqual(route.trailing(records, START), (3, 2, ""))
        text = (self.dir / "summary").read_text()
        self.assertIn("| 2026-12-05 | 3 | 1 | 0 | 1 | 0 | 66.7% |", text)
        self.assertIn("This group: 1 preempted (0 late) and 1 unfinished, of 3 shards.", text)

    def test_a_failed_result_reader_records_unknown_outcomes(self):
        # The result step failed: no outcome is known, so the record says so
        # and the rate reads as unknown (route routes nothing for 24 h).
        records = self.ledger({}, RESULT_OUTCOME="failure", SHARDS_RESULT="")
        self.assertEqual(records, {f"{PARENT}/1": record(START, len(KEYS), 0, outcome_unknown=True)})
        self.assertEqual(route.trailing(records, START)[2],
                         "a routed group's shard outcomes are unknown (its result reader failed)")
        text = (self.dir / "summary").read_text()
        self.assertIn("This group: outcomes unknown (the result reader failed), of 3 shards.", text)
        self.assertIn("| 2026-12-05 | 0 | 0 | 0 | 0 | 3 | unknown |", text)
        self.assertTrue(any("outcomes are unknown" in line for line in self.said))

    def test_records_dated_ahead_of_now_are_dropped(self):
        ahead = {f"{PARENT - 1}/1": record(START + timedelta(hours=3), 42, 0),
                 f"{PARENT - 2}/1": record(START + timedelta(minutes=4), 42, 1)}
        self.api.answers[ARTIFACTS] = {"artifacts": [ledger_artifact(1, START)]}
        self.api.answers[f"{ARTIFACTS}/1/zip"] = ledger_zip(ahead)
        records = self.ledger({"main/1": "success"})
        self.assertEqual(set(records), {f"{PARENT - 2}/1", f"{PARENT}/1"})

    def test_invalid_outcomes_are_refused(self):
        for outcomes in ({}, {"main/1": "passed"}, []):
            with self.subTest(outcomes=outcomes), self.assertRaises(ValueError):
                route.ledger(self.api, self.env(outcomes), now=self.clock.now, say=silent)
        with self.assertRaises(ValueError):
            route.ledger(self.api, self.env({}, RESULT_OUTCOME="failure", SHARDS='{"include": []}'),
                         now=self.clock.now, say=silent)


def parity_module():
    """futureagi/.ci/check_collected_ids.py, imported from its path."""
    path = SCRIPTS.parent.parent / "futureagi/.ci/check_collected_ids.py"
    spec = importlib.util.spec_from_file_location("check_collected_ids_for_budget", path)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


class ApiBudgetTest(unittest.TestCase):
    def test_the_routing_jobs_spend_at_most_55_calls(self):
        # README, "API budget": every routing job's cap plus the relay's one
        # artifact download, pinned. A 304 is not counted (GitHub does not
        # count it). 44 before route's fork check added FORK_CHECK_CALLS (17).
        self.assertEqual(route.group_call_budget(), 77)
        self.assertEqual(route.CALL_CAPS["route"], 6 + route.FORK_CHECK_CALLS)
        self.assertEqual(route.FORK_CHECK_CALLS, 33)
        self.assertEqual(route.group_call_budget(), sum(route.CALL_CAPS.values()) + 2)
        self.assertLessEqual(route.group_call_budget(), route.GROUP_CALL_LIMIT)
        self.assertEqual(set(route.CALL_CAPS), {"route", "relay", "capacity", "watch", "pickup", "result", "ledger"})

    def test_the_whole_routed_group_spends_at_most_sixty_one_calls(self):
        # The routing jobs plus what the group's own run spends outside the
        # script and a hosted group would not: collection's cross-run
        # download of the GCE run's one merged records artifact (one listing,
        # one download) and terminal parity's one read of this run's
        # listings after a rerun (at most 4 pages, capped by its maker).
        self.assertEqual(route.FOLLOW_ON_CALLS, {"collection": 2, "terminal-parity-rerun": 4})
        # 50 before route's fork check (FORK_CHECK_CALLS, 17).
        self.assertEqual(route.routed_group_call_budget(), 83)
        self.assertEqual(route.GROUP_CALL_LIMIT, 83)
        self.assertLessEqual(route.routed_group_call_budget(), route.GROUP_CALL_LIMIT)
        self.assertEqual(route.ROUTE_MIN_QUOTA, route.routed_group_call_budget())

    def test_the_download_artifact_calls_are_a_structural_documented_bound(self):
        # Every call in the 61 is capped by its maker except the two
        # actions/download-artifact copies (the relay's hand-off bundle, the
        # merged records gce-records copies in for collection). Their 2 calls each are a structural
        # bound: each step downloads ONE artifact, by name, from ONE known run
        # (run-id), at the action's pinned commit: one listing of that run's
        # artifacts of that name, one download request. No other step of
        # these workflows reads another run's artifacts.
        workflows = SCRIPTS.parent / "workflows"
        pin = "uses: actions/download-artifact@d3f86a106a0bac45b974a628896c90dbdf5c8093 # v4.3.0\n"
        for name, job, artifact, run in (
            ("backend-queue-gce.yml", "relay", route.HANDOFF_BUNDLE, "${{ inputs.parent_run_id }}"),
            ("backend-ci.yml", "gce-records", route.MERGED_RECORDS, "${{ needs.gce.outputs.run_id }}"),
        ):
            text = (workflows / name).read_text()
            with self.subTest(workflow=name, job=job):
                self.assertEqual(text.count("run-id:"), 1)  # the one cross-run read in the file
                self.assertEqual(text.count("github-token:"), 1)
                steps = re.split(r"(?m)^      - ", text.split(f"\n  {job}:\n", 1)[1].split("\n\n  ", 1)[0])
                cross = [step for step in steps if "run-id:" in step]
                self.assertEqual(len(cross), 1)
                step = cross[0]
                self.assertIn(pin, step)
                self.assertIn(f"          name: {artifact}\n", step)
                self.assertIn(f"          run-id: {run}\n", step)
                self.assertNotIn("pattern:", step)
                self.assertNotIn("merge-multiple:", step)
        self.assertEqual(route.ACTION_CALLS, {"relay": 2})
        self.assertEqual(route.FOLLOW_ON_CALLS["collection"], route.ACTION_CALLS["relay"])
        # Their own retries are NOT in the 61 (README, "API budget"), so the
        # 61 excludes them. UNVERIFIED reading of @actions/artifact v2 (a
        # canary go/no-go item to measure): getArtifactPublic uses plugin-retry
        # with retries=5 and doNotRetry 400/401/403/404/422, so a 429 on the
        # listing is retried; the download request is not. Up to 7 calls per
        # copy, 14 for the two (4 of them in the 61), about 71 for the whole
        # group if they fire.
        # Pinned so a change to the stated reading is a reviewed change.
        self.assertEqual(route.ACTION_RETRIES_UNCOUNTED, {"listing": 5, "download": 0})
        copies = len(route.ACTION_CALLS) + 1  # the relay's and gce-records' (for collection)
        worst = copies * (1 + route.ACTION_RETRIES_UNCOUNTED["listing"] + 1 + route.ACTION_RETRIES_UNCOUNTED["download"])
        self.assertEqual(worst, 14)
        self.assertEqual(route.routed_group_call_budget() - 2 * route.ACTION_CALLS["relay"] + worst, 93)

    def test_terminal_parity_reads_this_run_once_counted_and_never_retried(self):
        # check_collected_ids.py's reader of this run's listings after a
        # rerun, driven here: one try per page (a 403, a 429 or a 502 stops
        # at once, no pause), and no page past RERUN_PARITY_PAGES in all.
        parity = parity_module()
        self.assertEqual(parity.RERUN_PAGE_CAP, route.RERUN_PARITY_PAGES)
        jobs_url = f"repos/{REPO}/actions/runs/{PARENT}/jobs?filter=all&per_page={parity.JOBS_PAGE_SIZE}"
        artifacts_url = f"repos/{REPO}/actions/runs/{PARENT}/artifacts?per_page=100"
        calls = []

        def listing(jobs, artifacts):
            def gh_api(args, **kwargs):
                calls.append((args[0], kwargs))
                rows, field = (jobs, "jobs") if "/jobs?" in args[0] else (artifacts, "artifacts")
                size = int(re.search(r"per_page=([0-9]+)", args[0])[1])
                page = int(re.search(r"&page=([0-9]+)\Z", args[0])[1])
                return {"total_count": len(rows), field: rows[(page - 1) * size:page * size]}
            return gh_api

        # Attempt 1 at its largest: 3 jobs pages and 1 artifacts page, the cap
        # exactly; then nothing more is sent.
        reader = parity.CappedPages(parity.RERUN_PAGE_CAP)
        with mock.patch.object(parity, "gh_api", listing(list(range(90)), list(range(100)))):
            self.assertEqual(len(reader(jobs_url, "jobs")), 90)
            self.assertEqual(len(reader(artifacts_url, "artifacts")), 100)
            self.assertEqual(len(calls), route.RERUN_PARITY_PAGES)
            self.assertTrue(all(kwargs == {"once": True} for _, kwargs in calls))
            with self.assertRaisesRegex(ValueError, "read budget is spent"):
                reader(artifacts_url, "artifacts")
            self.assertEqual(len(calls), route.RERUN_PARITY_PAGES)
        # A later attempt lists every attempt's jobs: refused after its first
        # page, the rest never read.
        calls.clear()
        with mock.patch.object(parity, "gh_api", listing(list(range(124)), [])):
            with self.assertRaisesRegex(ValueError, "5 pages, past the 4-page read budget"):
                parity.CappedPages(parity.RERUN_PAGE_CAP)(jobs_url, "jobs")
        self.assertEqual(len(calls), 1)
        # A 403, a 429 or a 502: one try, no pause, the verdict fails.
        for stderr in (b"gh: HTTP 429: rate limit exceeded", b"gh: HTTP 403: Forbidden", b"gh: HTTP 502"):
            tries = []

            def run(cmd, **_):
                tries.append(cmd)
                return subprocess.CompletedProcess(cmd, 1, b"", stderr)
            with self.subTest(stderr=stderr), mock.patch.object(parity.subprocess, "run", run), \
                    mock.patch.object(parity.time, "sleep") as slept, self.assertRaises(parity.GhApiError):
                parity.CappedPages(parity.RERUN_PAGE_CAP)(jobs_url, "jobs")
            self.assertEqual(len(tries), 1)
            self.assertFalse(slept.called)
        # verify_run reads this run's listings through it, once.
        text = (SCRIPTS.parent.parent / "futureagi/.ci/check_collected_ids.py").read_text()
        self.assertEqual(text.count("reader=CappedPages(RERUN_PAGE_CAP),"), 1)

    def test_the_follow_on_bounds_match_their_makers(self):
        workflows = SCRIPTS.parent / "workflows"
        ci = (workflows / "backend-ci.yml").read_text()
        # gce-records reads the GCE run's records over REST (run-id with a
        # token) on the pool leg only: the one merged artifact, by name. It
        # copies them into this run under the GCE run's id, never as
        # collected-ids-* (terminal parity's receipts).
        records = ci.split("\n  gce-records:\n", 1)[1].split("\n  shard-runner:\n", 1)[0]
        self.assertEqual(records.count("          run-id: "), 1)
        self.assertIn(f"          name: {route.MERGED_RECORDS}\n          path: ${{{{ runner.temp }}}}/collected\n"
                      "          run-id: ${{ needs.gce.outputs.run_id }}\n", records)
        copy = f"          name: {route.MERGED_RECORDS}-${{{{ needs.gce.outputs.run_id }}}}\n"
        self.assertEqual(records.count(copy), 1)
        self.assertIn("    needs: [gce, gce-result]\n", records)
        self.assertIn("    permissions:\n      actions: read # the GCE shard run's records\n    steps:\n", records)
        self.assertNotIn("checkout", records)
        self.assertFalse(route.MERGED_RECORDS.startswith("collected-ids-"))
        # Collection reads only this run's artifacts (no run-id, no token, no
        # permissions block of its own): the copy, by name, on the pool leg.
        collection = ci.split("\n  collection:\n", 1)[1].split("\n  terminal-parity:\n", 1)[0]
        self.assertNotIn("run-id:", collection)
        self.assertNotIn("github-token:", collection)
        self.assertNotIn("\n    permissions:", collection)
        self.assertIn(copy + "          path: ${{ runner.temp }}/collected\n", collection)
        # The GCE run's merge job makes that artifact, one directory per
        # shard record, and keeps the shards' own artifacts (terminal parity
        # reads each); the result reader waits for it by its name.
        gce = (workflows / "backend-queue-gce.yml").read_text()
        merge = gce.split("\n  merge-records:\n", 1)[1]
        self.assertIn(f"    name: {route.MERGE_JOB}\n", merge)
        self.assertFalse(route.MERGE_JOB.startswith(route.SHARD_PREFIX))
        for line in (f"          name: {route.MERGED_RECORDS}\n", "          pattern: collected-ids-*\n",
                     "          separate-directories: true\n", "          delete-merged: false\n"):
            self.assertIn(line, merge)
        # Terminal parity's one round of this run's listings after a rerun,
        # and its jobs page size.
        parity = (SCRIPTS.parent.parent / "futureagi/.ci/check_collected_ids.py").read_text()
        self.assertRegex(parity, r"(?m)^RERUN_SETTLE_PAUSES = \(\)$")
        self.assertEqual(route.RERUN_PARITY_ROUNDS, 1)
        self.assertEqual(parity.count("pauses=RERUN_SETTLE_PAUSES,"), 1)
        page = int(re.search(r"(?m)^JOBS_PAGE_SIZE = ([0-9]+)$", parity)[1])
        # On attempt 1 the cap is never what turns a routed group red. This
        # run's jobs (filter=all lists one attempt then): the queue's two,
        # Backend CI's own (the skipped test matrix listed once, the rerun job
        # once per shard at most), in 3 pages.
        queue = (workflows / "backend-queue-ci.yml").read_text()
        own = len(re.findall(r"(?m)^  [a-z][a-z0-9-]*:$", ci.split("\njobs:\n", 1)[1]))
        jobs = len(re.findall(r"(?m)^  [a-z][a-z0-9-]*:$", queue.split("\njobs:\n", 1)[1])) - 1 + own
        listed = jobs - 1 + route.MIN_GROUP_SHARDS
        self.assertLessEqual(-(-listed // page), route.RERUN_PARITY_PAGES - 1)
        # This run's artifacts in 1 page of 100: every upload outside the
        # shard steps, the saved-dump upload of the database action, and per
        # rerun shard the shard steps' uploads that a merge group makes (the
        # timing and impact uploads are for dev pushes only). A job whose
        # condition starts "!cancelled() && github.event_name == 'push'" (or
        # 'pull_request') never runs in a merge group: its uploads are not
        # in the listing.
        upload = "uses: actions/upload-artifact@"
        shard = ci.split("    steps: &backend_shard_steps\n", 1)[1].split("\n  saml-multiworker:\n", 1)[0]
        per_shard = sum(upload in step and "github.event_name == 'push'" not in step
                        for step in re.split(r"(?m)^      - ", shard))
        self.assertEqual(per_shard, 2)
        database = (SCRIPTS.parent / "actions/backend-test-packages/database/action.yml").read_text()
        other_events = sum(
            body.count(upload)
            for body in re.split(r"(?m)^  [\w-]+:\n", ci.split("\njobs:\n", 1)[1])
            if re.search(r"(?m)^    if: \$\{\{ !cancelled\(\) && github\.event_name == '(push|pull_request)' && ", body)
        )
        self.assertEqual(other_events, 4)  # timings 2, impact-log 1, candidate-receipt 1
        others = ci.count(upload) - shard.count(upload) - other_events + queue.count(upload) + database.count(upload)
        self.assertLessEqual(others + per_shard * route.MIN_GROUP_SHARDS, 100)

    def test_every_cap_covers_its_loop_at_every_allowed_timeout(self):
        offsets = route.poll_offsets
        # rate_limit, the queued count, the ledger listing, LEDGER_READS
        # downloads, the fork check (the comparison and the pull request
        # reads), the dispatch.
        self.assertEqual(route.CALL_CAPS["route"],
                         1 + 1 + 1 + route.LEDGER_READS + route.FORK_CHECK_CALLS + 1)
        self.assertEqual(route.CALL_CAPS["relay"], 1 + len(offsets(route.RELAY_SECONDS, *route.SCHEDULES["relay"])))
        self.assertEqual(route.CALL_CAPS["capacity"], 2)
        for limit in range(1, route.MAX_PICKUP_MINUTES + 1):
            _, stop = route.pickup_bounds(limit)
            window = route.watch_seconds(limit)
            watch = offsets(window, *route.SCHEDULES["watch"], last=True)
            with self.subTest(limit=limit):
                self.assertLessEqual(1 + len(watch), route.CALL_CAPS["watch"])
                # The watchdog's last read is at its window itself, at least
                # POLL_SECONDS after the read before it.
                self.assertEqual(watch[-1], window)
                self.assertTrue(all(b - a >= route.POLL_SECONDS for a, b in zip(watch, watch[1:])), watch)
                self.assertLessEqual(len(offsets(stop, *route.SCHEDULES["pickup"], last=True)) + route.CANCEL_TRIES,
                                     route.CALL_CAPS["pickup"])
        # Exactly full at the maximum, and the next minute would not fit
        # pickup: MAX_PICKUP_MINUTES is the longest timeout the caps allow.
        _, stop = route.pickup_bounds(route.MAX_PICKUP_MINUTES)
        self.assertEqual(len(offsets(stop, *route.SCHEDULES["pickup"], last=True)) + route.CANCEL_TRIES,
                         route.CALL_CAPS["pickup"])
        _, stop = route.pickup_bounds(route.MAX_PICKUP_MINUTES + 1)
        self.assertGreater(len(offsets(stop, *route.SCHEDULES["pickup"], last=True)) + route.CANCEL_TRIES,
                           route.CALL_CAPS["pickup"])
        self.assertEqual(route.CALL_CAPS["watch"], 1 + len(offsets(route.watch_seconds(route.MAX_PICKUP_MINUTES),
                                                                   *route.SCHEDULES["watch"], last=True)))
        self.assertEqual(offsets(route.watch_seconds(route.MAX_PICKUP_MINUTES), *route.SCHEDULES["watch"], last=True),
                         [0, 105, 315, 735, 1215, 1680])
        self.assertEqual(offsets(route.watch_seconds(route.DEFAULT_PICKUP_MINUTES), *route.SCHEDULES["watch"],
                                 last=True), [0, 105, 315, 735, 1215, 1500])
        for leg in ("gce", "hosted"):
            found = offsets(route.RESULT_SECONDS[leg], *route.SCHEDULES[f"result-{leg}"], last=leg == "hosted")
            self.assertLessEqual(len(found), route.CALL_CAPS["result"])
        # After a fallback the last read is at the window itself, 15 minutes
        # (RESULT_SECONDS["hosted"] is reached, not only stated).
        hosted = offsets(route.RESULT_SECONDS["hosted"], *route.SCHEDULES["result-hosted"], last=True)
        self.assertEqual(hosted, [60, 120, 240, 480, 720, 900])
        self.assertEqual(route.CALL_CAPS["ledger"], 1 + route.LEDGER_READS)
        self.assertEqual(route.ACTION_CALLS, {"relay": 2})
        # The pool leg reads at least once at or after the longest rerun bound
        # (a shard job at the trusted workflow's cap plus the lost-runner lag),
        # and its last read is at its window, which also covers the merge job
        # after them (a read, not only the stated window).
        pool = offsets(route.RESULT_SECONDS["gce"], *route.SCHEDULES["result-gce"])
        self.assertGreaterEqual(pool[-1], (route.SHARD_TIMEOUT_CAP_MINUTES + route.LOST_RUNNER_LAG_MINUTES) * 60)
        self.assertEqual(pool[-1], route.RESULT_SECONDS["gce"])
        self.assertGreaterEqual(pool[-1], (route.SHARD_TIMEOUT_CAP_MINUTES + route.LOST_RUNNER_LAG_MINUTES
                                           + route.MERGE_JOB_MINUTES) * 60)

    def test_the_budget_trims_add_at_most_five_minutes_to_a_verdict(self):
        # The reads dropped to fit the whole group in 50 calls (the budget
        # before route's fork check added its own 11), each against
        # the schedule before it, over each loop's longest window: for EVERY
        # moment a verdict can become readable, the first read now at or
        # after it comes at most 5 minutes after the first read before did,
        # and no loop's longest pause grew. The watchdog's and pickup's
        # windows depend on GCE_PICKUP_TIMEOUT_MIN: checked at EVERY allowed
        # value (1 to MAX_PICKUP_MINUTES). The watchdog also reads at its
        # window's end (last=True), so a verdict readable after the earlier
        # schedule's last read is still read, by the window's end.
        cases = [("relay", (60, 60, 480), route.RELAY_SECONDS, False),
                 ("result-gce", (300, 300, 600), route.RESULT_SECONDS["gce"], False)]
        for limit in range(1, route.MAX_PICKUP_MINUTES + 1):
            cases += [("watch", (0, 30, 480), route.watch_seconds(limit), False),
                      ("pickup", (120, 120, 600), route.pickup_bounds(limit)[1], True)]
        worst_watch = 0
        for loop, old, window, last in cases:
            then = route.poll_offsets(window, *old, last=last)
            now = route.poll_offsets(window, *route.SCHEDULES[loop], last=last or loop == "watch")
            worst = 0
            for ready in range(window + 1):
                was = next((t for t in then if t >= ready), None)
                is_now = next((t for t in now if t >= ready), None)
                if loop == "watch":
                    self.assertIsNotNone(is_now, (loop, window, ready))
                if was is not None:
                    self.assertIsNotNone(is_now, (loop, window, ready))
                    worst = max(worst, is_now - was)
            if loop == "watch":
                worst_watch = max(worst_watch, worst)
            with self.subTest(loop=loop, window=window, worst=worst):
                self.assertLessEqual(worst, 5 * 60)
                self.assertLessEqual(route.SCHEDULES[loop][2], old[2])
        # The figure gce_route's SCHEDULES comment and README state.
        self.assertEqual(worst_watch, 285)
        # The watchdog's earlier trim to (0, 60, 480) failed this: a verdict
        # readable at 421 s waited for 900 s where it had been read at 450.
        then = route.poll_offsets(route.watch_seconds(13), 0, 30, 480)
        trimmed = route.poll_offsets(route.watch_seconds(13), 0, 60, 480)
        self.assertEqual(next(t for t in trimmed if t >= 421) - next(t for t in then if t >= 421), 450)
        # So did round 5's (0, 90, 480) without a last read, at the default
        # timeout (a 1500 s window): a verdict readable at 1111 s, read at
        # 1410 s before, was never read.
        then = route.poll_offsets(route.watch_seconds(route.DEFAULT_PICKUP_MINUTES), 0, 30, 480)
        round5 = route.poll_offsets(route.watch_seconds(route.DEFAULT_PICKUP_MINUTES), 0, 90, 480)
        self.assertEqual((next(t for t in then if t >= 1111), next((t for t in round5 if t >= 1111), None)),
                         (1410, None))
        # The result reader's first read: 10 minutes (was 5); its later reads
        # every 10 minutes, as before from minute 10.
        self.assertEqual(route.poll_offsets(route.RESULT_SECONDS["gce"], *route.SCHEDULES["result-gce"])[:3],
                         [600, 1200, 1800])
        # The fifth saving, the merge-records job (2 calls for collection in
        # place of one per shard), is not a schedule trim; its wait is bounded
        # instead (README, "API budget"). The job's timeout is
        # MERGE_JOB_MINUTES (the workflow's figure, its step's below it), and
        # it starts as the last shard job ends, so before the read that first
        # sees every shard finished. The next read comes MERGE_WAIT_SECONDS
        # after that read: a merge job that got a runner at once is read at
        # most 5 minutes after the shards' verdict was readable. For every
        # read of the pool leg's schedule that can be that read with a read
        # left, and every moment within the timeout the merge job can end
        # at, pinned here; and the wait never adds a read, never reads past
        # the window and keeps reads POLL_SECONDS apart.
        gce = (SCRIPTS.parent / "workflows/backend-queue-gce.yml").read_text()
        merge = gce.split("\n  merge-records:\n", 1)[1]
        job_minutes = int(re.search(r"(?m)^    timeout-minutes: ([0-9]+)$", merge)[1])
        step_minutes = int(re.search(r"(?m)^        timeout-minutes: ([0-9]+)$", merge)[1])
        self.assertEqual(job_minutes, route.MERGE_JOB_MINUTES)
        self.assertLess(step_minutes, job_minutes)
        self.assertEqual(route.MERGE_WAIT_SECONDS, route.MERGE_JOB_MINUTES * 60)
        self.assertLessEqual(route.MERGE_WAIT_SECONDS, 5 * 60)
        self.assertGreaterEqual(route.MERGE_WAIT_SECONDS, route.POLL_SECONDS)
        grid = route.poll_offsets(route.RESULT_SECONDS["gce"], *route.SCHEDULES["result-gce"])
        for seen_at in grid:
            settled, reads = [], []
            for at in route.result_reads(grid, settled):
                reads.append(at)
                if at == seen_at:
                    settled.append(at)
            with self.subTest(seen_at=seen_at):
                self.assertEqual(reads[:reads.index(seen_at) + 1], [t for t in grid if t <= seen_at])
                self.assertLessEqual(len(reads), route.CALL_CAPS["result"])
                self.assertLessEqual(reads[-1], route.RESULT_SECONDS["gce"])
                self.assertTrue(all(b - a >= route.POLL_SECONDS for a, b in zip(reads, reads[1:])), reads)
                if seen_at < grid[-1]:
                    for ended in range(seen_at + 1, seen_at + job_minutes * 60 + 1):
                        self.assertLessEqual(next(t for t in reads if t >= ended) - seen_at, 5 * 60)
        # Without a settled read the schedule is unchanged.
        self.assertEqual(list(route.result_reads(grid, [])), grid)
        # The pool leg's window covers the longest shard, the lag and that
        # job, and its last read is at the window (pinned above).
        self.assertGreaterEqual(route.RESULT_SECONDS["gce"], (route.SHARD_TIMEOUT_CAP_MINUTES
                                                               + route.LOST_RUNNER_LAG_MINUTES + job_minutes) * 60)

    def test_the_shard_timeout_cap_covers_every_planned_leg(self):
        # backend-ci.yml's legs (suite, name, markers, timeout minutes, count)
        # are what the trusted shard workflow runs, each for min(its timeout,
        # SHARD_TIMEOUT_CAP_MINUTES); the hosted rerun runs a leg for its own
        # timeout. rerun_cutoff reads them from the plan.
        text = (SCRIPTS.parent / "workflows/backend-ci.yml").read_text()
        timeouts = [int(t) for t in re.findall(r'(?m)^ +[a-z_]+=\$\(legs .* ([0-9]+) "\$[A-Z_]+"\)$', text)]
        self.assertEqual(sorted(timeouts), [30, 45, 50])
        self.assertLessEqual(max(timeouts), route.SHARD_TIMEOUT_CAP_MINUTES)
        self.assertEqual(route.SHARD_TIMEOUT_CAP_MINUTES, 60)
        self.assertEqual(route.LOST_RUNNER_LAG_MINUTES, 15)
        self.assertIn("    timeout-minutes: ${{ matrix.timeout }}\n",
                      text.split("\n  gce-rerun:\n", 1)[1].split("\n  timings:\n", 1)[0])
        # The pool leg's window covers the longest bound, and its job's
        # timeout covers the window and the ledger.
        result = text.split("\n  gce-result:\n", 1)[1].split("\n  gce-rerun:\n", 1)[0]
        job_timeout = int(re.search(r"(?m)^    timeout-minutes: ([0-9]+)$", result)[1])
        self.assertGreater(job_timeout * 60, route.RESULT_SECONDS["gce"] + 60)
        self.assertGreaterEqual(route.RESULT_SECONDS["gce"],
                                (route.SHARD_TIMEOUT_CAP_MINUTES + route.LOST_RUNNER_LAG_MINUTES) * 60)
        # The result reader's "late" reaches the ledger.
        self.assertIn("          PREEMPTED_LATE: ${{ steps.result.outputs.late }}\n", result)

    def test_every_loop_reads_at_least_thirty_seconds_apart_and_backs_off(self):
        self.assertGreaterEqual(route.POLL_SECONDS, 30)
        for loop, (first, pause, longest) in route.SCHEDULES.items():
            with self.subTest(loop=loop):
                self.assertGreaterEqual(first, 0)
                self.assertGreaterEqual(pause, route.POLL_SECONDS)
                self.assertGreaterEqual(longest, pause)
                found = route.poll_offsets(6000, first, pause, longest)
                gaps = [b - a for a, b in zip(found, found[1:])]
                self.assertTrue(all(gap >= route.POLL_SECONDS for gap in gaps))
                self.assertEqual(gaps, sorted(gaps))

    def test_the_relay_downloads_one_hand_off_artifact(self):
        # ACTION_CALLS counts one listing and one download for the relay.
        text = (SCRIPTS.parent / "workflows/backend-queue-gce.yml").read_text()
        relay = text.split("\n  relay:\n", 1)[1].split("\n  backend:\n", 1)[0]
        self.assertEqual(relay.count("actions/download-artifact@"), 1)
        self.assertIn(f"          name: {route.HANDOFF_BUNDLE}\n", relay)
        self.assertEqual(route.HANDOFF_BUNDLE, "backend-shard-plan")
        ci = (SCRIPTS.parent / "workflows/backend-ci.yml").read_text()
        self.assertIn(f"          name: {route.HANDOFF_BUNDLE}\n", ci.split("\n  plan:\n", 1)[1].split("\n  test:\n")[0])

    def test_the_relay_job_timeout_covers_its_stated_bounds(self):
        # The wait reads last at 24 minutes, inside its step's timeout; every
        # later step has its own timeout; the job's timeout covers them all
        # plus at least 5 minutes for the checkout and job setup.
        text = (SCRIPTS.parent / "workflows/backend-queue-gce.yml").read_text()
        relay = text.split("\n  relay:\n", 1)[1].split("\n  backend:\n", 1)[0]
        job = int(re.search(r"(?m)^    timeout-minutes: ([0-9]+)$", relay)[1])
        steps = re.split(r"(?m)^      - ", relay)[1:]
        timeouts = {}
        for step in steps:
            found = re.search(r"(?m)^        timeout-minutes: ([0-9]+)$", step)
            self.assertTrue(found or step.startswith("uses: actions/checkout@"), step.split("\n", 1)[0])
            if found:
                timeouts[step.split("\n", 1)[0]] = int(found[1])
        wait = route.poll_offsets(route.RELAY_SECONDS, *route.SCHEDULES["relay"])[-1]
        self.assertEqual(wait, 24 * 60)
        self.assertGreaterEqual(timeouts["id: relay"] * 60, wait + 2 * 60)
        self.assertEqual(len(timeouts), 7)  # the wait, the copy, capacity and four hand-overs
        self.assertGreaterEqual(job, sum(timeouts.values()) + 5)
        self.assertEqual((job, sum(timeouts.values())), (60, 54))

    def test_a_dry_run_of_one_routed_group_stays_inside_the_budget(self):
        # Every job of one routed group on constructed payloads, each with its
        # own counted FakeApi and cap; one shard is preempted. Prints the
        # measured counts. Answers here change on every read (no 304s)
        # except where nothing moved.
        clock = Clock()
        counts = {}

        def api(job_name):
            fake = FakeApi(clock, cap=route.CALL_CAPS[job_name])
            counts[job_name] = fake
            return fake

        ledger_groups = {f"{PARENT - 1}/1": record(START - timedelta(hours=1), 42, 0)}
        fake = api("route")
        fake.answers[RATE_LIMIT] = {"resources": {"core": {"remaining": 5000}}}
        fake.answers[ARTIFACTS] = {"artifacts": [ledger_artifact(1, START)]}
        fake.answers[f"{ARTIFACTS}/1/zip"] = ledger_zip(ledger_groups)
        # The fork check at its longest: MAX_GROUP_PRS pull requests, every
        # one from this repository.
        comparison, pulls, base = queue_chain([(number, REPO) for number in range(1, route.MAX_GROUP_PRS + 1)])
        fake.answers[COMPARE] = comparison
        fake.answers.update(pulls)
        event = pathlib.Path(self.enterContext(tempfile.TemporaryDirectory())) / "event.json"
        event.write_text(json.dumps({"merge_group": {"base_sha": base, "head_sha": SHA, "base_ref": "refs/heads/dev",
                                                     "head_ref": "refs/heads/" + BRANCH}}))
        env = {"MODE": "gce", "GITHUB_REPOSITORY": REPO, "GITHUB_REF": "refs/heads/" + BRANCH,
               "GITHUB_RUN_ID": str(PARENT), "GITHUB_RUN_ATTEMPT": "1", "MAX": "84", "GITHUB_SHA": SHA,
               "GITHUB_EVENT_PATH": str(event)}
        self.assertEqual(route.route(fake, env, now=clock.now, say=silent), "gce")
        self.assertEqual(fake.gets[-1 - route.MAX_GROUP_PRS:],
                         [COMPARE] + [pull_path(number) for number in range(route.MAX_GROUP_PRS, 0, -1)])

        fake = api("relay")
        fake.answers[PARENT_RUN] = {"id": PARENT, "event": "merge_group", "path": route.QUEUE_PATH,
                                    "name": "Backend merge queue", "head_repository": {"full_name": REPO},
                                    "head_sha": SHA, "head_branch": BRANCH, "run_attempt": 1, "status": "in_progress"}
        plan_done = START + timedelta(minutes=10)
        fake.answers[PARENT_JOBS] = lambda at: {"jobs": [
            job("backend / plan", "completed", "gh", "success") if at >= plan_done
            else {**running("backend / plan", "gh"), "updated_at": iso(at)}]
            + ([job("backend / GCE shards", "in_progress", "gh")] if at >= plan_done else [])}
        self.assertTrue(route.relay(fake, {**env, "GITHUB_SHA": SHA, "PARENT_RUN_ID": str(PARENT),
                                           "PARENT_RUN_ATTEMPT": "1"}, now=clock.now, sleep=clock.sleep, say=silent))

        fake = api("capacity")
        with tempfile.TemporaryDirectory() as directory:
            plan = pathlib.Path(directory) / "plan.json"
            plan.write_text(json.dumps({"shards": SHARDS, "db_artifact": "", "db_recipe": ""}))
            fake.answers[f"{RUNS}?status=queued&per_page=100"] = {"total_count": 0, "workflow_runs": []}
            fake.answers[f"{RUNS}?status=in_progress&per_page=100"] = {"total_count": 1, "workflow_runs": [{"id": GCE}]}
            self.assertEqual(route.capacity(fake, {"GITHUB_REPOSITORY": REPO, "GITHUB_RUN_ID": str(GCE),
                                                   "PLAN": str(plan), "MAX": "84"}, say=silent)["go"], "true")

        start = clock.at
        picked = start + timedelta(minutes=4)
        finished = start + timedelta(minutes=50)
        gce_jobs = lambda at: {"jobs": (  # noqa: E731
            [passed(NAMES[0]), lost(NAMES[1]), passed(NAMES[2]), merged()] if at >= finished
            else [{**(running(n) if at >= picked else job(n, created=start)), "updated_at": iso(at)} for n in NAMES])}
        fake = api("watch")
        fake.answers[RUNS] = {"workflow_runs": [gce_run()]}
        fake.answers[GCE_JOBS] = gce_jobs
        verdict = route.watch(fake, {"GITHUB_REPOSITORY": REPO, "GITHUB_SHA": SHA, "GITHUB_RUN_ID": str(PARENT),
                                     "GITHUB_RUN_ATTEMPT": "1", "SHARDS": SHARDS},
                              now=clock.now, sleep=clock.sleep, say=silent)
        self.assertEqual(verdict["leg"], "gce")

        # Pickup started with the relay's end: it reads the watchdog's verdict.
        clock_pickup = Clock()
        clock_pickup.at = start
        fake = FakeApi(clock_pickup, cap=route.CALL_CAPS["pickup"])
        counts["pickup"] = fake
        fake.answers[PARENT_JOBS] = lambda at: {"jobs": [
            watchdog() if at >= clock.at else {**watchdog("in_progress", marker=None), "updated_at": iso(at)}]}
        self.assertEqual(route.pickup(fake, {"GITHUB_REPOSITORY": REPO, "GITHUB_RUN_ID": str(GCE),
                                             "PARENT_RUN_ID": str(PARENT), "PARENT_RUN_ATTEMPT": "1"},
                                      now=clock_pickup.now, sleep=clock_pickup.sleep, say=silent), "gce")

        fake = api("result")
        fake.answers[GCE_JOBS] = gce_jobs
        outcomes, rerun, late = route.result(fake, {"GITHUB_REPOSITORY": REPO, "SHARDS": SHARDS,
                                                    "GCE_RUN_ID": str(GCE), "LEG": "gce"},
                                             now=clock.now, sleep=clock.sleep, say=silent)
        self.assertEqual(rerun, [LEGS[1]])

        fake = api("ledger")
        fake.answers[ARTIFACTS] = {"artifacts": [ledger_artifact(1, START)]}
        fake.answers[f"{ARTIFACTS}/1/zip"] = ledger_zip(ledger_groups)
        with tempfile.TemporaryDirectory() as directory:
            route.ledger(fake, {"GITHUB_REPOSITORY": REPO, "GITHUB_RUN_ID": str(PARENT), "GITHUB_RUN_ATTEMPT": "1",
                                "SHARDS_RESULT": json.dumps(outcomes), "PREEMPTED_LATE": json.dumps(late),
                                "LEDGER": str(pathlib.Path(directory) / "l.json")},
                         now=clock.now, say=silent)

        # Terminal parity reads this run's listings once after the rerun,
        # counted by its own capped reader: an attempt-1 run of about 62 jobs
        # and 97 artifacts.
        parity = parity_module()
        reader = parity.CappedPages(parity.RERUN_PAGE_CAP)

        def own_run(args, **_):
            rows, field = (list(range(62)), "jobs") if "/jobs?" in args[0] else (list(range(97)), "artifacts")
            size = int(re.search(r"per_page=([0-9]+)", args[0])[1])
            page = int(re.search(r"&page=([0-9]+)\Z", args[0])[1])
            return {"total_count": len(rows), field: rows[(page - 1) * size:page * size]}
        with mock.patch.object(parity, "gh_api", own_run):
            root = f"repos/{REPO}/actions/runs/{PARENT}"
            reader(f"{root}/jobs?filter=all&per_page={parity.JOBS_PAGE_SIZE}", "jobs")
            reader(f"{root}/artifacts?per_page=100", "artifacts")

        measured = {name: fake.counted for name, fake in counts.items()}
        for name, counted in measured.items():
            with self.subTest(job=name):
                self.assertLessEqual(counted, route.CALL_CAPS[name])
        total = sum(measured.values()) + sum(route.ACTION_CALLS.values())
        self.assertLessEqual(total, route.group_call_budget())
        self.assertLessEqual(reader.calls, route.FOLLOW_ON_CALLS["terminal-parity-rerun"])
        # With a rerun the group's own run adds the follow-on calls (collection
        # at its structural bound, terminal parity as counted): the whole
        # group stays inside 61.
        whole = total + route.FOLLOW_ON_CALLS["collection"] + reader.calls
        self.assertLessEqual(whole, route.routed_group_call_budget())
        self.assertLessEqual(whole, route.GROUP_CALL_LIMIT)
        print(f"dry run, counted REST calls per job: {measured} + relay artifact {route.ACTION_CALLS['relay']}"
              f" = {total} of {route.group_call_budget()}; with collection {route.FOLLOW_ON_CALLS['collection']}"
              f" and terminal parity {reader.calls}: {whole} of {route.routed_group_call_budget()}", file=sys.stderr)


class SummaryTest(Case):
    def test_each_job_prints_its_call_counter_for_its_group(self):
        with tempfile.TemporaryDirectory() as directory:
            path = pathlib.Path(directory) / "summary"
            self.api.counted, self.api.conditional = 7, 3
            route.report_calls({"GITHUB_STEP_SUMMARY": str(path), "PARENT_RUN_ID": "100", "PARENT_RUN_ATTEMPT": "2"},
                               "pickup", self.api)
            route.report_calls({"GITHUB_STEP_SUMMARY": str(path), "GITHUB_RUN_ID": "100", "GITHUB_RUN_ATTEMPT": "2",
                                "WATCH_CALLS": "6", "ROUTE_CALLS": "4", "LEG": "gce"}, "result", self.api)
            text = path.read_text()
        budget = route.group_call_budget()
        self.assertIn(f"| pickup | 100/2 | 7 | {route.CALL_CAPS['pickup']} | 3 | {budget} |", text)
        self.assertIn(f"| result | 100/2 | 7 | {route.CALL_CAPS['result']} | 3 | {budget} |", text)
        # One group total: route 4 + watchdog 6 + results 7 counted; the GCE
        # run's jobs (6 + 2 + 10 + 2), the ledger (3), collection (2) and
        # terminal parity after a rerun (4) at their bounds.
        self.assertIn("This group's REST calls: 17 counted (results 7, route 4, watchdog 6) + at most 29 not counted"
                      " here (relay, capacity and pickup (GCE run) 20, ledger 3, collection 2, terminal parity"
                      " after a rerun 4) = at most 46, of a 83-call worst case per routed group.", text)

    def test_the_group_total_never_exceeds_the_routed_group_budget(self):
        for env in ({"LEG": "gce"}, {"LEG": "hosted"}, {"LEG": "gce", "ROUTE_CALLS": "x", "WATCH_CALLS": ""}):
            self.api.counted = route.CALL_CAPS["result"]
            with self.subTest(env=env):
                here, most, _ = route.group_total(env, self.api)
                self.assertLessEqual(most, route.routed_group_call_budget())
        # Unknown counts are taken at their caps: the worst case exactly.
        self.assertEqual(route.group_total({"LEG": "gce"}, self.api)[1], route.routed_group_call_budget())


class MainTest(unittest.TestCase):
    def test_outputs_are_single_lines_and_unknown_commands_fail(self):
        with tempfile.TemporaryDirectory() as directory:
            out = pathlib.Path(directory) / "out"
            route.write_outputs({"leg": "gce", "run_id": "200"}, out)
            self.assertEqual(out.read_text(), "leg=gce\nrun_id=200\n")
            with self.assertRaises(ValueError):
                route.write_outputs({"shards": "a\nb"}, out)
            self.assertEqual(route.main(["gce_route.py", "nope"], env={"GITHUB_OUTPUT": str(out)}), 2)
            self.assertEqual(route.main(["gce_route.py"], env={"GITHUB_OUTPUT": str(out)}), 2)

    def test_route_publishes_its_call_count_for_the_group_total(self):
        # Routing off: no call at all, and the count says so.
        with tempfile.TemporaryDirectory() as directory:
            out = pathlib.Path(directory) / "out"
            self.assertEqual(route.main(["gce_route.py", "route"], env={
                "GITHUB_OUTPUT": str(out), "GITHUB_REPOSITORY": REPO, "MODE": ""}), 0)
            self.assertEqual(out.read_text(), "runner=hosted\ncalls=0\n")


if __name__ == "__main__":
    unittest.main()
