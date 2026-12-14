"""Chaos simulator for the batch train (devflow_train.py).

A discrete-event world (pull requests, dev, the merge queue, CI runs, issues,
people) answers the train's own GitHub client at the HTTP level: the world
subclasses devflow_train.GitHub and overrides request() only, so every read
and write goes through the train's real call(), graphql(), pages(), gather(),
attach_*(), tick(), plan(), execute(), Live and run_cmd() loop. Time is the
world's clock: devflow_train.time is a shim whose sleep() advances the world,
and each request costs simulated latency, so world events (a push, a queue
landing, a wipe) can land in the middle of a tick.

Faults come from one seed, expanded up front into an explicit timed list
(Scenario.faults) so delta debugging can drop faults one by one. Every random
draw comes from its own stream keyed by (seed, entity), never a shared one.

Invariants are judged from the world's ground truth, never from the train's
view (Checker). Run:

    python3 .github/scripts/devflow_chaos.py run --seed 7 --days 1
    python3 .github/scripts/devflow_chaos.py campaign --seeds 0-99 --jobs 16
    python3 .github/scripts/devflow_chaos.py shrink --seed 7 --inv I2
    python3 .github/scripts/devflow_chaos.py incident   # 8 Dec 2026 replay

Offline: no network, no token. --data takes a JSON of real pull request
templates (files, labels, conflicts); without it the world is synthetic.
"""

from __future__ import annotations

import argparse
import base64
import calendar
import contextlib
import hashlib
import heapq
import io
import json
import os
import random
import re
import sys
import time as _time
import urllib.parse

SCRIPTS = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, SCRIPTS)
import devflow_train as T  # noqa: E402

REPO = "future-agi/future-agi"
OWNER = "future-agi"
APP_GQL = "futureagi-devflow-train"
APP_REST = APP_GQL + "[bot]"
APPROVER = "devflow-approver"
ACTIONS_APP = 15368
REQUIRED = [
    {"context": c, "app_id": ACTIONS_APP}
    for c in ("Backend Tests Pass", "E2E Tests Pass", "Python Lint Pass")
]
AGG = {r["context"] for r in REQUIRED}
EPOCH0 = calendar.timegm((2026, 12, 8, 0, 0, 0))
HUMANS = [f"dev{i}" for i in range(40)]
REVIEWERS = ["bob", "carol", "maria", "omar"]
HOLDS = ("train:hold", "needs-human", "autopilot-high")


class StopSim(BaseException):
    """The horizon passed: unwinds the train loop (never caught by it)."""


def h64(*keys) -> int:
    return int.from_bytes(hashlib.sha256(repr(keys).encode()).digest()[:8], "big")


def rng(*keys) -> random.Random:
    return random.Random(h64(*keys))


def u(*keys) -> float:
    return h64(*keys) / 2**64


def iso(t: float) -> str:
    return _time.strftime("%Y-%m-%dT%H:%M:%SZ", _time.gmtime(t))


# --- CI model -----------------------------------------------------------------

# Durations (minutes) from pr-runner-load-2026-12-08.md and the overnight
# audit: a pytest shard runs ~33 min, a queue build ~53 min median.
WORKFLOWS = {
    "backend": dict(file="backend-ci.yml", name="Backend CI", agg="Backend Tests Pass",
                    jobs=["plan", "pytest shard 1", "pytest shard 2", "pytest shard 3"],
                    minutes=(38, 62)),
    "e2e": dict(file="e2e-ci.yml", name="E2E CI", agg="E2E Tests Pass",
                jobs=["e2e harness", "e2e (distributed, 1/2)", "e2e (distributed, 2/2)"],
                minutes=(20, 45)),
    "lint": dict(file="python-lint.yml", name="Python lint", agg="Python Lint Pass",
                 jobs=["lint"], minutes=(2, 5)),
    "update": dict(file="update-ci.yml", name="Update CI", agg=None, jobs=["update"],
                   minutes=(30, 100)),
}
QUEUE_FILES = {"backend": "backend-queue-ci.yml", "e2e": "e2e-ci.yml", "lint": "python-lint.yml"}
QUEUE_MINUTES = (40, 70)
INFRA_LOGS = [
    ("dependency failed to start: container futureagi-e2e-kafka-1 is unhealthy\n"
     "Error: i/o timeout dialing 10.0.0.4:9092", True),
    ("toomanyrequests: You have reached your pull rate limit", True),
    ("##[error]The runner has received a shutdown signal.", False),
    ("Error: The operation was canceled.", False),
]


def test_log(tests, frames=(), passed_retry=False) -> str:
    """A backend shard log in the shape classify_failure/failing_tests read."""
    out = [f"FAILED {t} - AssertionError" for t in tests]
    out.append(f"##[group]Retry of {len(tests)} failed test(s)")
    out += [f"{f}:12: in helper" for f in frames]
    if not passed_retry:
        out += [f"FAILED {t} - AssertionError" for t in tests]
    out.append("##[endgroup]")
    if passed_retry:
        out.append(f"##[warning]{len(tests)} test(s) failed, then passed on retry")
    return "\n".join(out) + "\n"


class Params(dict):
    """Rates per hour or per event, at 1x; `scale` multiplies the faults."""

    DEFAULTS = dict(
        days_active=1.0, days_quiet=0.75, inflow_per_day=155, initial_ready=40,
        p_red=0.06, p_red_ee_only=0.2, p_pair=0.004, p_conflict_synth=0.02,
        p_fix_red=0.8, fix_hours=(2, 8), rebase_hours=(0.5, 4), review_minutes=(20, 120),
        p_flake2=0.002, p_infra=0.025, p_sigmiss=0.3, p_infra_cancel=0.25,
        p_startup=0.003, p_nonreq_red=0.03, p_metrics_scoped=0.5, p_fork=0.02,
        p_hold_label=0.03, p_high=0.08, p_migration=0.06,
        runner_delay=(0.5, 4.0), approve_delay=(1, 10),
        queue_width=6, queue_timeout_min=240,
        tick_interval=90, loop_minutes=330, restart_delay=(1, 6),
        # Faults per hour of the active phase (1x), and their sizes.
        f_wipe=0.12, f_wipe_min=(3, 40), f_base_real=0.05, f_base_real_min=(10, 130),
        f_base_false=0.08, f_base_false_min=(20, 240), f_push=0.6, f_enqueue=0.5,
        f_dequeue=0.12, f_jump=0.08, f_hold=0.3, f_dismiss=0.2, f_api5xx=0.4,
        f_api403=0.15, f_timeout=0.5, f_partial=0.15, f_stale=0.2, f_null=0.1,
        f_ghost=0.1, f_starve=0.05, f_overlap=0.04, f_vars=0.0, f_skew=0.0,
        f_merge_race=0.0, f_close=0.1,
        api_window_min=(1, 8), api_p=0.15,
        automerge_direct_when_no_queue=True, automerge_requeue_after_wipe=False,
        reader_limit=15000, app_limit=5000, fix_loop=False,
        env=dict(DEVFLOW_TRAIN_MAX_BATCH="8", DEVFLOW_TRAIN_MIN_BATCH="3",
                 DEVFLOW_TRAIN_MAX_ROLLUPS="4", DEVFLOW_TRAIN_MAX_WAIT_MIN="120",
                 DEVFLOW_TRAIN_AUTO_APPROVE="true", DEVFLOW_TRAIN_ADOPT_QUEUED="true",
                 DEVFLOW_TRAIN_CULPRIT_MODE="on", DEVFLOW_TRAIN_CONFLICT_CHECK="off"),
    )

    def __init__(self, scale: float = 1.0, **over):
        super().__init__({k: (dict(v) if isinstance(v, dict) else v) for k, v in self.DEFAULTS.items()})
        self.update(over)
        self["scale"] = scale

    def rate(self, name: str) -> float:
        return self[name] * self["scale"]


# --- The world ----------------------------------------------------------------


class Change:
    __slots__ = ("cid", "pr", "red", "pair", "tpl", "stale")

    def __init__(self, cid, pr, red, tpl, stale=False):
        self.cid, self.pr, self.red, self.tpl, self.stale = cid, pr, red, tpl, stale


class Commit:
    """dev_index: the dev tip index this commit sits on; extra: changes and
    commits it holds beyond that dev tip."""

    __slots__ = ("sha", "parents", "dev_index", "extra", "anc", "msg", "author", "signed", "made")

    def __init__(self, sha, parents, dev_index, extra, anc, msg, author, signed, made):
        self.sha, self.parents, self.dev_index, self.extra = sha, parents, dev_index, extra
        self.anc, self.msg, self.author, self.signed, self.made = anc, msg, author, signed, made


class PR:
    def __init__(self, number, **kw):
        self.number = number
        self.title = kw.get("title", f"feat: change {number}")
        self.author = kw.get("author", "dev0")
        self.author_type = kw.get("author_type", "User")
        self.branch = kw.get("branch", f"feat/TH-{number}-change")
        self.head = kw["head"]
        self.draft = False
        self.fork = kw.get("fork", False)
        self.labels: set = set(kw.get("labels", ()))
        self.state = "OPEN"
        self.reviews: list = []
        self.comments: list = []
        self.timeline: list = []
        self.auto_merge = None
        self.automerge_consumed = False
        self.files = kw.get("files", [])
        self.body = kw.get("body", "")
        self.rollup = kw.get("rollup", False)
        self.tpl = kw.get("tpl")
        self.version = 1
        self.created = kw.get("created", 0.0)
        self.full = kw.get("full", False)  # its Backend CI runs the Metrics legs
        self.red_tests = kw.get("red_tests")


class Entry:
    def __init__(self, pr, at, jump=False, solo=False, by="app"):
        self.pr, self.at, self.jump, self.solo, self.by = pr, at, jump, solo, by
        self.group = None  # group commit sha
        self.base = None   # the commit the group was built on
        self.runs: list = []
        self.passed = False
        self.unmergeable_at = None


class Run:
    __slots__ = ("id", "wf", "file", "name", "event", "head", "branch", "status", "conclusion",
                 "created", "started", "completed", "attempt", "jobs", "ghost", "full", "pr",
                 "attempt_jobs", "env_at", "suite", "display")

    def __init__(self, **kw):
        for k in self.__slots__:
            setattr(self, k, kw.get(k))


class World:
    def __init__(self, seed: int, params: Params, scenario: "Scenario"):
        self.seed, self.p, self.sc = seed, params, scenario
        self.now = EPOCH0
        self.horizon = EPOCH0 + (params["days_active"] + params["days_quiet"]) * 86400
        self.active_end = EPOCH0 + params["days_active"] * 86400
        self.events: list = []
        self.seq = 0
        self.depth = 0
        self.sha_n = 0
        self.commits: dict = {}
        self.changes: dict = {}
        self.landed_at: dict = {}   # change id or commit sha -> dev index it landed at
        self.dev_tips: list = []
        self.dev_changes: list = []  # dev index -> [change ids landed there]
        self.prs: dict = {}
        self.next_number = 1000
        self.refs: dict = {}  # branch -> sha
        self.queue: list = []
        self.queue_on = True
        self.queue_snapshots: list = []
        self.runs: dict = {}
        self.run_n = 10**6
        self.job_n = 10**8
        self.checks: dict = {}  # sha -> [check run dict]
        self.logs: dict = {}
        self.issues: dict = {}
        self.issue_n = 50000
        self.comment_n = 9 * 10**8
        self.env_breaks: list = []  # (start, end, workflow key, job)
        self.api_faults: list = []  # (start, end, role, kind)
        self.ghost_until: dict = {}
        self.skew = 0.0
        self.calls: dict = {"reader": 0, "app": 0, "approver": 0}
        self.hour_calls: dict = {}
        self.checker = Checker(self)
        self.trace = hashlib.sha256()
        self.stats = dict(landed=0, landed_rollup=0, landed_solo=0, landed_person=0, entries=0,
                          rollups=0, rollup_runs=0, queue_builds=0, ticks=0, tick_fail=0,
                          loop_deaths=0, loops=0, red_landed=0, untested_full=0, ee_escapes=0)
        self.rounds: dict = {}
        self.progress: dict = {}
        self.landed_prs: dict = {}
        self.ready_at: dict = {}
        self.loop_active = False
        self.loop_gap_started = None
        self.overlap_until = 0.0
        self.ghost_live = None
        self.approve_jobs_on_loop_runner = False
        self.dev_root()

    # -- events
    def at(self, t: float, fn, *args):
        self.seq += 1
        heapq.heappush(self.events, (t, self.seq, fn, args))

    def advance(self, dt: float):
        target = self.now + dt
        if self.depth:
            self.now = target
            return
        while self.events and self.events[0][0] <= target:
            t, _, fn, args = heapq.heappop(self.events)
            self.now = max(self.now, t)
            self.depth += 1
            try:
                fn(*args)
            finally:
                self.depth -= 1
        self.now = target

    # -- commits and trees
    def new_sha(self) -> str:
        self.sha_n += 1
        return format(0xC0FFEE * 10**12 + self.sha_n, "040x")

    def dev_root(self):
        sha = self.new_sha()
        self.commits[sha] = Commit(sha, [], 0, frozenset(), frozenset(), "root", "web-flow", False, self.now)
        self.dev_tips.append(sha)
        self.dev_changes.append([])
        self.landed_at[sha] = 0
        self.refs["dev"] = sha

    @property
    def dev(self) -> str:
        return self.dev_tips[-1]

    def has(self, commit: Commit, cid) -> bool:
        li = self.landed_at.get(cid)
        return (li is not None and li <= commit.dev_index) or cid in commit.extra

    def is_ancestor(self, x: str, y: str) -> bool:
        if x == y:
            return True
        cy = self.commits[y]
        return self.has(cy, x) or x in cy.anc

    def make_commit(self, parents, msg, author="web-flow", signed=False, add=()):
        """A commit on `parents`: its tree is theirs plus `add` changes."""
        cs = [self.commits[p] for p in parents]
        idx = max(c.dev_index for c in cs)
        extra = set(add)
        anc = set()
        for c in cs:
            extra |= {x for x in c.extra if not (self.landed_at.get(x, 10**9) <= idx)}
            anc |= {a for a in c.anc if not (self.landed_at.get(a, 10**9) <= idx)}
            if not (self.landed_at.get(c.sha, 10**9) <= idx):
                anc.add(c.sha)
        sha = self.new_sha()
        self.commits[sha] = Commit(sha, list(parents), idx, frozenset(extra), frozenset(anc),
                                   msg, author, signed, self.now)
        return sha

    def prs_in(self, sha: str) -> set:
        c = self.commits[sha]
        out = {self.changes[x].pr for x in c.extra if x in self.changes}
        return out

    def tree_changes(self, sha: str) -> list:
        """The changes of a commit beyond dev's root (landed ones included)."""
        c = self.commits[sha]
        out = [x for x in c.extra if x in self.changes]
        for i in range(1, c.dev_index + 1):
            out += self.dev_changes[i]
        return out

    def conflicts(self, a: str, b: str) -> bool:
        """Merging b into a conflicts: a change only one side has clashes
        with a change only the other has (real pair matrix or synthetic)."""
        ca, cb = self.commits[a], self.commits[b]
        only_a = [x for x in ca.extra if x in self.changes and not self.has(cb, x)]
        only_b = [x for x in cb.extra if x in self.changes and not self.has(ca, x)]
        lo, hi = sorted((ca.dev_index, cb.dev_index))
        span = [x for i in range(lo + 1, hi + 1) for x in self.dev_changes[i]]
        if ca.dev_index < cb.dev_index:
            only_b += span
        else:
            only_a += span
        # A head that conflicts with dev (real merge-tree) conflicts on any merge until rebased.
        if any(self.changes[x].stale for x in only_a + only_b if x in self.changes):
            return True
        for x in only_a:
            for y in only_b:
                if self.sc.clash(self.changes[x], self.changes[y]):
                    return True
        return False

    def same_tree(self, a: str, b: str) -> bool:
        if a == b:
            return True
        ca, cb = self.commits[a], self.commits[b]
        ta = {x for x in ca.extra if x in self.changes}
        tb = {x for x in cb.extra if x in self.changes}
        lo, hi = sorted((ca.dev_index, cb.dev_index))
        span = {x for i in range(lo + 1, hi + 1) for x in self.dev_changes[i]}
        if ca.dev_index == hi:
            ta |= span
        if cb.dev_index == hi:
            tb |= span
        return ta == tb

    # -- truth
    def truth(self, sha: str, suite: str, at: float) -> dict:
        """job key (workflow, job) -> cause, for the deterministic reds of a
        tree under a suite ("full", "pr", "queue", "push"), and env breaks."""
        c = self.commits[sha]
        present = {}
        for x in list(c.extra) + [y for i in range(1, c.dev_index + 1) for y in self.dev_changes[i]]:
            ch = self.changes.get(x)
            if ch:
                present.setdefault(ch.pr, []).append(ch)
        out = {}
        for pr, chs in present.items():
            for ch in chs:
                # Red only on a dev newer than the one it was written on: its
                # own run passed (8 Dec audit: "each member passed alone").
                # Once landed (its landing tree passed), it is dev's own code.
                if ch.red and c.dev_index > ch.red["dev_after"] and ch.cid not in self.landed_at:
                    if ch.red.get("ee") and suite == "queue":
                        continue
                    out.setdefault(("backend", ch.red["job"]), ("red", pr, ch.red["test"]))
        for a, b, job, test in self.sc.pairs:
            if a in present and b in present:
                out.setdefault(("backend", job), ("pair", (a, b), test))
        for s, e, wf, job in self.env_breaks:
            if s <= at < e:
                out.setdefault((wf, job), ("env", job, None))
        return out

    def green_on_dev(self, head: str) -> bool:
        """The head merged onto dev now: no deterministic red, no conflict."""
        if self.conflicts(self.dev, head):
            return False
        sha = self.make_commit([self.dev, head], "probe")
        bad = self.truth(sha, "full", -1)
        del self.commits[sha]
        return not bad

    # -- PRs
    def pr_by_head_branch(self, branch):
        for pr in self.prs.values():
            if pr.branch == branch and pr.state == "OPEN":
                return pr
        return None

    def review_decision(self, pr: PR) -> str:
        ok = any(r["state"] == "APPROVED" and r["commit"]["oid"] == pr.head
                 and r["author"]["login"].lower() != pr.author.lower() for r in pr.reviews)
        return "APPROVED" if ok else "REVIEW_REQUIRED"

    def mergeable(self, pr: PR):
        if pr.state != "OPEN":
            return "UNKNOWN"
        return "CONFLICTING" if self.conflicts(self.dev, pr.head) else "MERGEABLE"

    def in_queue(self, pr: PR) -> bool:
        return any(e.pr == pr.number for e in self.queue)

    def checks_green(self, sha: str) -> bool:
        states = T.check_states(self.contexts(sha, all_attempts=True), REQUIRED)
        return all(v == "success" for v in states.values())

    # -- check runs
    def add_check(self, sha, run: Run, name, status, conclusion=None, started=None, completed=None):
        self.checks.setdefault(sha, []).append(dict(
            name=name, status=status, conclusion=conclusion, started=started or self.now,
            completed=completed, run=run.id, attempt=run.attempt, wf=run.wf))

    def contexts(self, sha: str, all_attempts=False) -> list:
        """GraphQL contexts: each suite's (run's) latest attempt; REST lists every attempt."""
        latest = {}
        for c in self.checks.get(sha, []):
            latest[c["run"]] = max(latest.get(c["run"], 0), c["attempt"])
        out = []
        for c in self.checks.get(sha, []):
            if not all_attempts and c["attempt"] != latest[c["run"]]:
                continue
            out.append({
                "__typename": "CheckRun", "name": c["name"], "status": c["status"].upper(),
                "conclusion": (c["conclusion"] or "").upper() or None,
                "startedAt": iso(c["started"]), "completedAt": iso(c["completed"]) if c["completed"] else None,
                "checkSuite": {"id": f"CS_{c['run']}", "app": {"databaseId": ACTIONS_APP}},
            })
        return out

    def rollup_state(self, sha: str):
        cs = self.contexts(sha)
        if not cs:
            return None
        if any(c["status"] != "COMPLETED" for c in cs):
            return "PENDING"
        if any(c["conclusion"] not in ("SUCCESS", "SKIPPED", "NEUTRAL") for c in cs):
            return "FAILURE"
        return "SUCCESS"

    # -- CI
    def start_runs(self, sha, event, branch, pr=None, full=False, keys=("backend", "e2e", "lint", "update")):
        delay = rng(self.seed, "runner", sha, event).uniform(*self.p["runner_delay"]) * 60
        for key in keys:
            if event == "merge_group" and key == "update":
                continue
            self.run_n += 1
            wf = WORKFLOWS[key]
            file = QUEUE_FILES.get(key, wf["file"]) if event == "merge_group" else wf["file"]
            run = Run(id=self.run_n, wf=key, file=file, name=wf["name"] if event != "merge_group" or key != "backend" else "Backend merge queue",
                      event=event, head=sha, branch=branch, status="queued", conclusion=None,
                      created=self.now, started=None, completed=None, attempt=1, jobs=[],
                      ghost=False, full=full, pr=pr, attempt_jobs={}, env_at=None,
                      suite=("queue" if event == "merge_group" else "push" if event == "push" else "full" if full else "pr"),
                      display="")
            self.runs[run.id] = run
            self.at(self.now + delay, self.run_start, run.id, 1)

    def run_start(self, rid, attempt):
        run = self.runs[rid]
        if run.status == "completed" and attempt == run.attempt and run.conclusion == "cancelled":
            return
        if attempt != run.attempt:
            return
        run.status, run.started, run.env_at = "in_progress", self.now, self.now
        if u(self.seed, "startup", rid, attempt) < self.p.rate("p_startup") and run.event == "pull_request":
            run.status, run.conclusion, run.completed = "completed", "startup_failure", self.now
            return
        wf = WORKFLOWS[run.wf]
        names = list(wf["jobs"]) + (["metrics shard 1"] if run.wf == "backend" and (run.full or run.event == "merge_group") else [])
        prefix = "backend / " if run.event == "merge_group" and run.wf == "backend" else ""
        prev = {j["name"]: j for j in run.attempt_jobs.get(attempt - 1, [])}
        jobs = []
        for n in names:
            name = prefix + n
            if attempt > 1 and run.attempt_jobs.get("mode") == "failed" and prev.get(name, {}).get("conclusion") == "success":
                jobs.append(dict(prev[name]))
                continue
            self.job_n += 1
            jobs.append(dict(id=self.job_n, name=name, status="in_progress", conclusion=None, steps=[]))
        run.attempt_jobs[attempt] = jobs
        run.jobs = jobs
        for j in jobs:
            if j["status"] != "completed":
                self.add_check(run.head, run, j["name"], "in_progress")
        lo, hi = QUEUE_MINUTES if run.event == "merge_group" and run.wf == "backend" else wf["minutes"]
        dur = rng(self.seed, "dur", rid, attempt).uniform(lo, hi) * 60
        self.at(self.now + dur, self.run_done, rid, attempt)

    def run_done(self, rid, attempt):
        run = self.runs[rid]
        if attempt != run.attempt or run.status == "completed":
            return
        if run.ghost:
            return
        truth = self.truth(run.head, run.suite, run.env_at)
        fails = {}
        for j in run.jobs:
            if j["status"] == "completed":
                continue
            base = j["name"].split(" / ")[-1]
            cause = truth.get((run.wf, base))
            if base.startswith("metrics") and run.suite in ("pr",):
                cause = None
            if cause:
                kind, who, test = cause
                if kind in ("red", "pair"):
                    fails[j["id"]] = (cause, test_log([test], frames=[]))
                else:
                    fails[j["id"]] = (cause, f"##[error]{who}: self-test failed\nexit 1\n")
            elif base.startswith(("pytest", "e2e (")) and u(self.seed, "flake2", rid, attempt, base) < self.p.rate("p_flake2"):
                t = "tfc/tests/test_flaky_order.py::test_flaky"
                fails[j["id"]] = (("flake", None, t), test_log([t]))
        infra = u(self.seed, "infra", rid, attempt) < self.p.rate("p_infra")
        conclusion = "success"
        if infra:
            cand = [j for j in run.jobs if j["status"] != "completed" and not j["name"].endswith("lint")]
            if cand:
                j = cand[h64(self.seed, "infrajob", rid, attempt) % len(cand)]
                matched = u(self.seed, "sig", rid, attempt) >= self.p["p_sigmiss"]
                pool = [log for log, m in INFRA_LOGS if m == matched]
                log = pool[h64(self.seed, "infralog", rid) % len(pool)]
                fails[j["id"]] = (("infra", matched, None), log)
                if u(self.seed, "cancel", rid, attempt) < self.p["p_infra_cancel"]:
                    conclusion = "cancelled" if u(self.seed, "ck", rid) < 0.5 else "timed_out"
        if run.wf == "update" and u(self.seed, "nonreq", rid, attempt) < self.p.rate("p_nonreq_red"):
            j = run.jobs[0]
            fails[j["id"]] = (("nonreq", None, None), "update failed\n")
        for j in run.jobs:
            if j["status"] == "completed":
                continue
            j["status"] = "completed"
            if j["id"] in fails:
                j["conclusion"] = "failure"
                self.logs[j["id"]] = fails[j["id"]][1]
                j["_cause"] = fails[j["id"]][0]
            else:
                j["conclusion"] = "success"
                self.logs[j["id"]] = "ok\n"
            self.close_check(run, j["name"], j["conclusion"])
        if fails and conclusion == "success":
            conclusion = "failure"
        run.status, run.conclusion, run.completed = "completed", conclusion, self.now
        agg = WORKFLOWS[run.wf]["agg"]
        if agg:
            aname = ("backend / " + agg) if run.event == "merge_group" and run.wf == "backend" else agg
            concl = "success" if conclusion == "success" else ("cancelled" if conclusion == "cancelled" else "failure")
            self.add_check(run.head, run, aname, "completed", concl, self.now, self.now)
            # The aggregate is a job of the run too (GitHub lists it once the
            # jobs it needs finish): failed_jobs keeps only such runs.
            self.job_n += 1
            run.jobs = run.jobs + [dict(id=self.job_n, name=aname, status="completed", conclusion=concl, steps=[])]
            run.attempt_jobs[run.attempt] = run.jobs
            self.logs[self.job_n] = "aggregate\n"
        self.on_run_done(run)

    def close_check(self, run, name, conclusion):
        for c in self.checks.get(run.head, []):
            if c["run"] == run.id and c["attempt"] == run.attempt and c["name"] == name and c["status"] != "completed":
                c["status"], c["conclusion"], c["completed"] = "completed", conclusion, self.now

    def cancel_run(self, rid) -> int:
        run = self.runs.get(rid)
        if not run:
            return 404
        if run.status == "completed":
            return 409
        if run.ghost:
            return 202
        run.status, run.conclusion, run.completed = "completed", "cancelled", self.now
        for c in self.checks.get(run.head, []):
            if c["run"] == rid and c["status"] != "completed":
                c["status"], c["conclusion"], c["completed"] = "completed", "cancelled", self.now
        agg = WORKFLOWS[run.wf]["agg"]
        if agg:
            self.add_check(run.head, run, agg, "completed", "cancelled", self.now, self.now)
            self.job_n += 1
            run.jobs = run.jobs + [dict(id=self.job_n, name=agg, status="completed", conclusion="cancelled", steps=[])]
            run.attempt_jobs[run.attempt] = run.jobs
        self.on_run_done(run)
        return 202

    def rerun(self, rid, failed_only: bool):
        run = self.runs[rid]
        if run.status != "completed":
            return 403
        run.attempt += 1
        run.attempt_jobs["mode"] = "failed" if failed_only else "all"
        run.status, run.conclusion, run.completed = "queued", None, None
        if not failed_only and run.wf == "backend" and run.pr and "ci:full" in self.prs[run.pr].labels:
            run.full, run.suite = True, "full"
        self.at(self.now + rng(self.seed, "rr", rid, run.attempt).uniform(*self.p["runner_delay"]) * 60,
                self.run_start, rid, run.attempt)
        return 201

    def on_run_done(self, run: Run):
        if run.event == "merge_group":
            self.queue_step()
        elif run.event == "pull_request" and run.pr:
            pr = self.prs.get(run.pr)
            if pr and pr.auto_merge and pr.head == run.head:
                pr.automerge_consumed = False
            self.queue_step()

    # -- pushes
    def push_head(self, pr: PR, rebase: bool, fix: bool = False):
        """A new head: on top of the old head, or rebased on dev (a rewrite)."""
        if pr.state != "OPEN":
            return
        pr.version += 1
        cid = f"{pr.number}.{pr.version}"
        old = self.changes.get(f"{pr.number}.{pr.version - 1}")
        red = None if fix or not old else old.red
        if red and rebase:
            red = dict(red, dev_after=len(self.dev_tips) - 1)
        self.changes[cid] = Change(cid, pr.number, red, pr.tpl)
        if rebase:
            base_extra = [x for x in self.commits[pr.head].extra if x in self.changes and self.changes[x].pr != pr.number]
            sha = self.make_commit([self.dev], f"rebase #{pr.number}", add=[cid] + [])
            del base_extra
        else:
            sha = self.make_commit([pr.head], f"push #{pr.number}", add=[cid])
        for r in pr.reviews:
            if r["state"] == "APPROVED":
                r["state"] = "DISMISSED"
        # A push to a rollup member's branch never touches the rollup branch.
        for rid, run in list(self.runs.items()):
            if run.pr == pr.number and run.status != "completed" and run.event == "pull_request":
                self.cancel_run(rid)
        pr.head = sha
        self.refs[pr.branch] = sha
        if pr.auto_merge:
            pr.auto_merge = None
        for e in list(self.queue):
            if e.pr == pr.number:
                self.remove_entry(e, "manual", actor=("User", pr.author))
        self.start_runs(sha, "pull_request", pr.branch, pr=pr.number,
                        full=pr.full or "ci:full" in pr.labels)
        delay = rng(self.seed, "rev", pr.number, pr.version).uniform(*self.p["review_minutes"]) * 60
        self.at(self.now + delay, self.approve_pr, pr.number, sha)

    def approve_pr(self, number, sha, who=None):
        pr = self.prs.get(number)
        if not pr or pr.state != "OPEN" or pr.head != sha:
            return
        who = who or REVIEWERS[h64(self.seed, "who", number) % len(REVIEWERS)]
        pr.reviews.append(dict(state="APPROVED", authorAssociation="MEMBER", submittedAt=iso(self.now), body="",
                               commit={"oid": sha}, author={"__typename": "User", "login": who}, editor=None))

    # -- the merge queue
    def enqueue(self, pr: PR, by="app", jump=False) -> str | None:
        if not self.queue_on:
            return "Pull request is not in a merge queue: dev has no merge queue"
        if self.in_queue(pr):
            return "Pull request is already in the merge queue"
        if pr.state != "OPEN":
            return "Pull request is closed"
        e = Entry(pr.number, self.now, jump=jump, by=by)
        if jump:
            self.queue.insert(0, e)
            for x in self.queue[1:]:
                self.invalidate(x)
        else:
            self.queue.append(e)
        pr.timeline.append({"__typename": "AddedToMergeQueueEvent"})
        self.stats["entries"] += 1
        self.queue_step()
        return None

    def invalidate(self, e: Entry):
        # Clear first: cancelling re-enters queue_step, which must not read
        # its own cancels as the entry's failure.
        runs = e.runs
        e.group, e.base, e.runs, e.passed, e.unmergeable_at = None, None, [], False, None
        for rid in runs:
            run = self.runs[rid]
            if run.status != "completed" and not run.ghost:
                self.cancel_run(rid)

    def remove_entry(self, e: Entry, reason: str, actor=("Bot", "github-merge-queue")):
        if e not in self.queue:
            return
        i = self.queue.index(e)
        self.queue.remove(e)
        self.invalidate(e)
        for x in self.queue[i:]:
            self.invalidate(x)
        pr = self.prs.get(e.pr)
        if pr:
            pr.timeline.append({"__typename": "RemovedFromMergeQueueEvent", "reason": reason, "createdAt": iso(self.now),
                                "actor": {"__typename": actor[0], "login": actor[1]}})
            if e.by == "auto":
                pr.automerge_consumed = True
        self.queue_step()

    def queue_step(self):
        """Build the first width entries, remove reds and conflicts, land greens."""
        if not self.queue_on:
            return
        if getattr(self, "_in_step", False):
            self._step_again = True
            return
        self._in_step = True
        try:
            self._step_again = True
            while self._step_again:
                self._step_again = False
                self._queue_step()
        finally:
            self._in_step = False

    def _queue_step(self):
        changed = True
        while changed:
            changed = False
            base = self.dev
            for i, e in enumerate(self.queue[: self.p["queue_width"]]):
                pr = self.prs[e.pr]
                if e.group is None or e.base != base:
                    if e.group is not None:
                        self.invalidate(e)
                    if self.conflicts(base, pr.head):
                        if e.unmergeable_at is None:
                            e.unmergeable_at = self.now
                            self.at(self.now + 300, self.drop_unmergeable, e)
                        base = base
                        continue
                    e.base = base
                    e.group = self.make_commit([base, pr.head], T.merge_chain.merge_subject(pr.number, OWNER, pr.branch))
                    self.stats["queue_builds"] += 1
                    before = self.run_n
                    self.start_runs(e.group, "merge_group", f"gh-readonly-queue/dev/pr-{pr.number}-{e.group}", pr=None)
                    e.runs = list(range(before + 1, self.run_n + 1))
                if e.unmergeable_at is not None:
                    continue
                base = e.group
                runs = [self.runs[r] for r in e.runs]
                ahead_ok = all(x.passed for x in self.queue[:i])
                if ahead_ok and any(r.status == "completed" and r.conclusion != "success" for r in runs):
                    # GitHub blames an entry only once every entry ahead passed.
                    self.remove_entry(e, "failed_checks")
                    self._step_again = True
                    return
                if runs and all(r.status == "completed" and r.conclusion == "success" for r in runs):
                    e.passed = True
                elif e.at + self.p["queue_timeout_min"] * 60 < self.now and e.group:
                    self.remove_entry(e, "timed_out")
                    self._step_again = True
                    return
            while self.queue and self.queue[0].passed and self.queue[0].base == self.dev:
                e = self.queue.pop(0)
                self.land(e.group, e, how="queue")
                changed = True

    def drop_unmergeable(self, e: Entry):
        if e in self.queue and e.unmergeable_at is not None:
            self.remove_entry(e, "merge_conflict")

    def land(self, sha: str, e: Entry | None, how: str, pr: PR | None = None):
        """dev advances to sha: I1 checks a green run tested that exact tree."""
        self.checker.landing(sha, e, how)
        c = self.commits[sha]
        idx = len(self.dev_tips)
        newly = [x for x in c.extra if x in self.changes]
        for x in c.extra:
            self.landed_at.setdefault(x, idx)
        for a in c.anc:
            self.landed_at.setdefault(a, idx)
        self.landed_at[sha] = idx
        c.dev_index, c.extra, c.anc = idx, frozenset(), frozenset()
        self.dev_tips.append(sha)
        self.dev_changes.append(newly)
        self.refs["dev"] = sha
        landed_heads = {a for a, li in self.landed_at.items() if li == idx}
        for p in self.prs.values():
            if p.state == "OPEN" and p.head in landed_heads:
                p.state = "MERGED"
                via = ("rollup" if e and self.prs[e.pr].rollup else "person" if e and e.by == "person"
                       else "solo" if e else "direct")
                self.checker.merged(p, idx, via)
        self.start_runs(sha, "push", "dev", keys=("backend", "e2e"))
        # Older push runs cancel (concurrency on dev).
        for run in self.runs.values():
            if run.event == "push" and run.status != "completed" and run.head != sha and run.created < self.now - 600:
                self.cancel_run(run.id)
        self.trace.update(sha.encode())

    def snapshot_queue(self):
        self.queue_snapshots.append((self.now, [(e.pr, e.jump, e.group, e.passed) for e in self.queue], self.queue_on))
        self.queue_snapshots = self.queue_snapshots[-60:]
        self.at(self.now + 60, self.snapshot_queue)

    # -- auto-merge: GitHub enqueues a ready one; with no queue it merges directly
    def automerge_step(self):
        for pr in list(self.prs.values()):
            if pr.state != "OPEN" or not pr.auto_merge:
                continue
            if not self.checks_green(pr.head) or self.review_decision(pr) != "APPROVED":
                continue
            if self.queue_on:
                if not self.in_queue(pr) and not pr.automerge_consumed:
                    pr.automerge_consumed = True
                    self.enqueue(pr, by="auto")
            elif self.p["automerge_direct_when_no_queue"] and not self.conflicts(self.dev, pr.head):
                sha = self.make_commit([self.dev, pr.head], T.merge_chain.merge_subject(pr.number, OWNER, pr.branch))
                self.land(sha, None, how="direct", pr=pr)
        self.at(self.now + 60, self.automerge_step)

    # -- issues
    def file_issue(self, title, labels, body=""):
        self.issue_n += 1
        self.issues[self.issue_n] = dict(number=self.issue_n, title=title, labels=set(labels), state="open",
                                         body=body, created=self.now, closed=None)
        return self.issue_n

    def base_red_open(self, before: float | None = None) -> list:
        return [i for i in self.issues.values() if "base-red" in i["labels"] and i["state"] == "open"
                and (before is None or i["created"] < before)]


# --- Scenario: everything a seed decides, as explicit data ---------------------


class Scenario:
    def __init__(self, seed: int, p: Params, data: dict | None = None, faults: list | None = None,
                 incident: bool = False):
        self.seed, self.p = seed, p
        self.templates = (data or {}).get("templates") or synthetic_templates(seed)
        self.real_pairs = {tuple(x) for x in (data or {}).get("conflicts", [])}
        self.pairs: list = []
        self.faults = faults if faults is not None else self.make_faults(incident)

    def clash(self, a: Change, b: Change) -> bool:
        if a.pr == b.pr or a.tpl is None or b.tpl is None:
            return False
        ta, tb = self.templates[a.tpl], self.templates[b.tpl]
        if ta["id"] == tb["id"]:
            return u(self.seed, "selfclash", min(a.pr, b.pr), max(a.pr, b.pr)) < 0.3 and bool(ta.get("hot"))
        key = (min(ta["id"], tb["id"]), max(ta["id"], tb["id"]))
        if self.real_pairs:
            return key in self.real_pairs
        return u(self.seed, "clash", key) < self.p["p_conflict_synth"]

    def make_faults(self, incident: bool) -> list:
        if incident:
            return incident_faults()
        p, out = self.p, []
        hours = p["days_active"] * 24
        kinds = [
            ("wipe", "f_wipe"), ("base_real", "f_base_real"), ("base_false", "f_base_false"),
            ("push", "f_push"), ("enqueue", "f_enqueue"), ("dequeue", "f_dequeue"), ("jump", "f_jump"),
            ("hold", "f_hold"), ("dismiss", "f_dismiss"), ("api5xx", "f_api5xx"), ("api403", "f_api403"),
            ("timeout", "f_timeout"), ("partial", "f_partial"), ("stale", "f_stale"), ("null", "f_null"),
            ("ghost", "f_ghost"), ("starve", "f_starve"), ("overlap", "f_overlap"), ("close", "f_close"),
            ("skew", "f_skew"), ("vars", "f_vars"),
        ]
        for kind, rate in kinds:
            r = rng(self.seed, "faults", kind)
            n = poisson(r, p.rate(rate) * hours)
            for i in range(n):
                t = r.uniform(0.02, 0.98) * hours * 3600
                out.append({"t": round(t), "kind": kind, "k": i, "x": r.random(), "y": r.random()})
        return sorted(out, key=lambda f: (f["t"], f["kind"], f["k"]))


def poisson(r: random.Random, lam: float) -> int:
    n, t = 0, r.expovariate(1.0) if lam > 0 else 1e9
    while t < lam:
        n += 1
        t += r.expovariate(1.0)
    return n


def synthetic_templates(seed: int, n: int = 300) -> list:
    apps = ["tracer", "simulate", "accounts", "agentcc", "sdk", "model_hub", "evals", "tfc", "usage", "feed"]
    out = []
    for i in range(n):
        r = rng(seed, "tpl", i)
        app = apps[int(r.paretovariate(1.2)) % len(apps)]
        files = [f"futureagi/{app}/{'views' if r.random() < 0.5 else 'models'}/m{r.randint(0, 30)}.py"]
        if r.random() < 0.5:
            files.append(f"futureagi/{app}/tests/test_m{r.randint(0, 30)}.py")
        if r.random() < 0.3:
            files.append(f"frontend/src/pages/{app}/P{r.randint(0, 40)}.tsx")
        out.append({"id": i, "files": [[f, "MODIFIED"] for f in files], "hot": r.random() < 0.2,
                    "labels": [], "app": app})
    return out


def incident_faults() -> list:
    """8 Dec 2026 (UTC) as the coordinator and the logs give it, from 00:00Z:
    three queue-off windows, the `plan` self-test break (11:18-11:31Z), the
    E2E harness break (11:35-13:45Z, 4 base-reds), the approve job starved on
    the loop's one runner, the cap of 12 open rollups, people enqueueing solos,
    and the 13:50-14:03Z API timeouts that ended loop run 48072608338."""
    H = 3600
    out = [
        {"t": int(2.5 * H), "kind": "wipe", "k": 0, "x": 0.5, "y": 0.0, "dur": 25 * 60},
        {"t": int(6.0 * H), "kind": "wipe", "k": 1, "x": 0.5, "y": 0.0, "dur": 12 * 60},
        {"t": int(9.2 * H), "kind": "wipe", "k": 2, "x": 0.5, "y": 0.0, "dur": 35 * 60},
        {"t": int(11.3 * H), "kind": "base_real", "k": 0, "x": 0.0, "y": 0.0, "dur": 13 * 60, "wf": "backend", "job": "plan"},
        {"t": int(11.58 * H), "kind": "base_real", "k": 1, "x": 0.0, "y": 0.0, "dur": 130 * 60, "wf": "e2e", "job": "e2e harness", "issues": 4},
        {"t": 0, "kind": "starve_approve", "k": 0, "x": 0.0, "y": 0.0, "dur": 14 * H},
        {"t": int(13.83 * H), "kind": "timeout_burst", "k": 0, "x": 0.0, "y": 0.0, "dur": 14 * 60},
    ]
    for i, hr in enumerate((1.0, 3.0, 4.5, 7.0, 8.0, 10.0, 12.5, 15.0)):
        out.append({"t": int(hr * H), "kind": "enqueue", "k": i, "x": 0.3 + i / 20, "y": 0.0})
    return out


# --- The GitHub facade ----------------------------------------------------------

GQL_ALIAS = re.compile(r"pr(\d+): pullRequest\(number: (\d+)\)")


class SimGitHub(T.GitHub):
    """devflow_train.GitHub with request() answered by the world."""

    def __init__(self, world: World, role: str, token: str = "t", repo: str = REPO):
        super().__init__(token, repo)
        self.world, self.role = world, role

    def send(self, method, path, body=None, raw=False):
        """One call, answered by the world; GitHub.request (the train's own
        retry) wraps it."""
        w = self.world
        self.calls += 1
        w.calls[self.role] = w.calls.get(self.role, 0) + 1
        hour = int((w.now - EPOCH0) // 3600)
        key = (self.role, hour)
        w.hour_calls[key] = w.hour_calls.get(key, 0) + 1
        gql = path.lstrip("/") == "graphql"
        w.advance(rng(w.seed, "lat", w.calls[self.role], self.role).uniform(0.4, 2.0) if gql else
                  rng(w.seed, "lat", w.calls[self.role], self.role).uniform(0.1, 0.6))
        limit = w.p["reader_limit"] if self.role == "reader" else w.p["app_limit"]
        reset = EPOCH0 + (hour + 1) * 3600
        self.limits["graphql" if gql else "core"] = {"remaining": max(0, limit - w.hour_calls[key]), "reset": int(reset - w.skew)}
        fault = w.api_fault(self.role, method, path, body)
        if fault == "timeout":
            if method != "GET" and not (gql and "mutation" not in (body or {}).get("query", "")):
                if u(w.seed, "tw", w.calls[self.role]) < 0.5:
                    with contextlib.suppress(Exception):
                        w.api(self.role, method, path.lstrip("/"), body, raw)
            raise TimeoutError("timed out")
        if fault == "5xx":
            return 502, "<html>bad gateway</html>"
        if fault == "403":
            return 403, {"message": "You have exceeded a secondary rate limit."}
        status, out = w.api(self.role, method, path.lstrip("/"), body, raw, fault=fault)
        if raw:
            return status, out
        return status, json.loads(json.dumps(out)) if out is not None else None


if "send" not in vars(T.GitHub):
    # A train from before GitHub.send (no retry seam): answer request itself.
    SimGitHub.request = SimGitHub.send


def world_api(self: World, role, method, path, body, raw=False, fault=None):
    """Route one request. Returns (status, body)."""
    u_ = urllib.parse.urlsplit(path)
    route, q = u_.path, dict(urllib.parse.parse_qsl(u_.query))
    pre = f"repos/{REPO}/"
    if route == "graphql":
        return gql(self, role, body["query"], body.get("variables") or {}, fault)
    if not route.startswith(pre):
        return 404, {"message": "Not Found"}
    r = route[len(pre):]
    seg = r.split("/")
    if method == "GET":
        if r == "rules/branches/dev":
            if not self.queue_on:
                return 200, [{"type": "required_status_checks"}]
            return 200, [{"type": "merge_queue", "parameters": {"merge_method": "MERGE",
                                                               "max_entries_to_build": self.p["queue_width"]}}]
        if r == "branches/dev":
            return 200, {"commit": {"sha": self.dev}, "protection": {"required_status_checks": {"checks": REQUIRED}}}
        if seg[0] == "contents":
            name = "/".join(seg[1:])
            if name.endswith("/migrations"):
                app = name[: -len("/migrations")]
                files = sorted({f for x in self.tree_changes(self.dev)
                                for f, kind in self.prs[self.changes[x].pr].files
                                if kind == "ADDED" and f.startswith(app + "/migrations/")})
                if not files:
                    return 404, {"message": "Not Found"}
                return 200, [{"name": f.rsplit("/", 1)[1], "type": "file"} for f in files]
            text = POLICY.get(name)
            if text is None:
                return 404, {"message": "Not Found"}
            return 200, {"content": base64.b64encode(text.encode()).decode()}
        if seg[0] == "issues" and len(seg) == 3 and seg[2] == "comments":
            pr = self.prs.get(int(seg[1]))
            page, per = int(q.get("page", 1)), int(q.get("per_page", 30))
            items = (pr.comments if pr else [])[(page - 1) * per: page * per]
            return 200, [{"id": c["databaseId"], "body": c["body"],
                          "user": {"login": c["author"]["login"] + ("[bot]" if c["author"]["__typename"] == "Bot" else ""),
                                   "type": c["author"]["__typename"]}} for c in items]
        if seg[0] == "issues" and len(seg) == 1:
            want = q.get("labels")
            state = q.get("state", "open")
            out = [{"number": i["number"], "title": i["title"]} for i in sorted(self.issues.values(), key=lambda i: i["number"])
                   if want in i["labels"] and (state == "all" or i["state"] == state)]
            return 200, out
        if seg[0] == "compare":
            head = r.split("...", 1)[1]
            return 200, {"merge_base_commit": {"sha": self.merge_base(head)}}
        if seg[0] == "commits" and len(seg) == 2:
            c = self.commits.get(seg[1])
            if not c:
                return 404, {"message": "No commit"}
            return 200, commit_json(c)
        if seg[0] == "commits" and seg[2] == "check-runs":
            name = q.get("check_name")
            runs = [x for x in self.contexts(seg[1], all_attempts=True) if name is None or x["name"] == name]
            per = int(q.get("per_page", 100))
            page = int(q.get("page", 1))
            batch = runs[(page - 1) * per: page * per]
            return 200, {
                "total_count": len(runs),
                "check_runs": [
                    {
                        "name": x["name"],
                        "status": x["status"].lower(),
                        "conclusion": (x["conclusion"] or "").lower() or None,
                        "started_at": x["startedAt"],
                        "completed_at": x["completedAt"],
                        "app": {"id": ACTIONS_APP},
                        "check_suite": {"id": int(x["checkSuite"]["id"][3:])},
                    }
                    for x in batch
                ],
            }
        if seg[0] == "collaborators":
            login = urllib.parse.unquote(seg[1])
            if login in REVIEWERS or login in HUMANS:
                return 200, {"permission": "write"}
            return 404, {"message": "Not a collaborator"}
        if seg[0] == "pulls" and len(seg) == 1:
            branch = q.get("head", "").split(":", 1)[-1]
            return 200, [{"number": p.number, "node_id": f"PR_{p.number}", "head": {"sha": p.head}}
                         for p in self.prs.values() if p.state == "OPEN" and p.branch == branch]
        if seg[0] == "pulls" and len(seg) == 2:
            pr = self.prs.get(int(seg[1]))
            return (200, {"number": pr.number, "state": pr.state.lower(), "head": {"sha": pr.head}}) if pr else (404, {})
        if seg[0] == "pulls" and seg[2] == "files":
            pr = self.prs[int(seg[1])]
            return 200, [{"filename": f} for f, _ in pr.files][:100]
        if seg[0] == "actions":
            return actions_get(self, seg[1:], q, raw)
        return 404, {"message": f"no route GET {r}"}
    # writes
    if role == "reader" and method in ("POST", "PATCH", "DELETE") and seg[0] not in ("actions", "issues", "labels"):
        return 403, {"message": "Resource not accessible by integration"}
    if method == "POST" and r == "git/refs":
        branch = body["ref"][len("refs/heads/"):]
        if branch in self.refs:
            return 422, {"message": "Reference already exists"}
        self.refs[branch] = body["sha"]
        return 201, {"ref": body["ref"]}
    if method == "DELETE" and r.startswith("git/refs/heads/"):
        branch = r[len("git/refs/heads/"):]
        if self.refs.pop(branch, None) is None:
            return 422, {"message": "Reference does not exist"}
        return 204, None
    if method == "POST" and r == "merges":
        return merges(self, body)
    if method == "POST" and r == "pulls":
        return open_pull(self, body)
    if method == "PATCH" and seg[0] == "pulls" and len(seg) == 2:
        pr = self.prs[int(seg[1])]
        if "body" in body:
            pr.body = body["body"]
        if body.get("state") == "closed" and pr.state == "OPEN":
            pr.state = "CLOSED"
            for e in list(self.queue):
                if e.pr == pr.number:
                    self.remove_entry(e, "manual", actor=("Bot", APP_GQL))
            self.checker.closed(pr)
        return 200, {"number": pr.number}
    if method == "POST" and seg[0] == "pulls" and seg[2] == "reviews":
        pr = self.prs[int(seg[1])]
        pr.reviews.append(dict(state="APPROVED", authorAssociation="NONE", submittedAt=iso(self.now), body=body.get("body", ""),
                               commit={"oid": body["commit_id"]}, author={"__typename": "Bot", "login": APPROVER}, editor=None))
        return 200, {"id": 1}
    if method == "POST" and seg[0] == "issues" and len(seg) == 3 and seg[2] == "labels":
        pr = self.prs.get(int(seg[1]))
        for name in body["labels"]:
            self.checker.label_added(role, pr, name)
            pr.labels.add(name)
            if name == "ci:full":
                self.at(self.now + 120, label_workflow, self, pr.number)
        return 200, [{"name": n} for n in sorted(pr.labels)]
    if method == "DELETE" and seg[0] == "issues" and len(seg) == 4 and seg[2] == "labels":
        pr = self.prs.get(int(seg[1]))
        name = urllib.parse.unquote(seg[3])
        if name not in pr.labels:
            return 404, {"message": "Label does not exist"}
        pr.labels.discard(name)
        return 200, []
    if method == "POST" and seg[0] == "issues" and len(seg) == 3 and seg[2] == "comments":
        number = int(seg[1])
        self.comment_n += 1
        author = {"__typename": "Bot", "login": APP_GQL if role == "app" else "github-actions"}
        item = {"databaseId": self.comment_n, "body": body["body"], "author": author}
        if number in self.prs:
            self.prs[number].comments.append(item)
            self.checker.comment(number, body["body"], role)
        return 201, {"id": self.comment_n}
    if method == "PATCH" and r.startswith("issues/comments/"):
        cid = int(seg[2])
        for pr in self.prs.values():
            for c in pr.comments:
                if c["databaseId"] == cid:
                    c["body"] = body["body"]
                    self.checker.comment(pr.number, body["body"], role, edit=True)
                    return 200, {}
        return 404, {}
    if method == "POST" and r == "labels":
        return 422, {"message": "already_exists"}
    if method == "POST" and r == "issues":
        n = self.file_issue(body["title"], body.get("labels", []), body.get("body", ""))
        return 201, {"number": n}
    if method == "PATCH" and seg[0] == "issues" and len(seg) == 2:
        i = self.issues.get(int(seg[1]))
        if not i:
            return 404, {}
        i["body"] = body.get("body", i["body"])
        return 200, {}
    if seg[0] == "actions":
        return actions_post(self, role, seg[1:], body)
    return 404, {"message": f"no route {method} {r}"}


World.api = world_api


def commit_json(c: Commit) -> dict:
    signed = c.signed
    return {
        "sha": c.sha,
        "parents": [{"sha": p} for p in c.parents],
        "commit": {"message": c.msg, "verification": {"verified": signed}},
        "committer": {"login": "web-flow"},
        "author": {"login": c.author, "type": "Bot" if c.author.endswith("[bot]") else "User"},
    }


def merge_base(self: World, head: str) -> str:
    sha = head
    while True:
        c = self.commits[sha]
        if self.landed_at.get(sha) is not None:
            return sha
        if not c.parents:
            return sha
        sha = c.parents[0]


World.merge_base = merge_base


def merges(w: World, body: dict):
    branch, head = body["base"], body["head"]
    tip = w.refs.get(branch)
    if tip is None:
        return 404, {"message": "Base does not exist"}
    if head not in w.commits:
        return 404, {"message": "Head does not exist"}
    if w.is_ancestor(head, tip):
        return 204, None
    if w.conflicts(tip, head):
        return 409, {"message": "Merge conflict"}
    pr_n = int(re.match(r"Merge pull request #(\d+)", body["commit_message"])[1])
    w.checker.rollup_member(pr_n, head, branch)
    sha = w.make_commit([tip, head], body["commit_message"], author=APP_REST, signed=True)
    w.refs[branch] = sha
    c = w.commits[sha]
    return 201, commit_json(c)


def open_pull(w: World, body: dict):
    branch = body["head"]
    head = w.refs[branch]
    n = w.next_number
    w.next_number += 1
    pr = PR(n, title=body["title"], author=APP_GQL, author_type="Bot", branch=branch, head=head,
            body=body["body"], rollup=True, created=w.now)
    w.prs[n] = pr
    w.checker.rollup_opened(pr)
    w.stats["rollups"] += 1
    w.stats["rollup_runs"] += 1
    w.start_runs(head, "pull_request", branch, pr=n, full=True)
    return 201, {"number": n, "node_id": f"PR_{n}", "head": {"sha": head}}


def label_workflow(w: World, number: int):
    """backend-ci-full-label.yml: once the head's newest Backend CI run ends,
    re-run it if it lacked the Metrics legs (one try, then gives up)."""
    pr = w.prs.get(number)
    if not pr or pr.state != "OPEN" or "ci:full" not in pr.labels:
        return
    runs = [r for r in w.runs.values() if r.pr == number and r.wf == "backend" and r.head == pr.head and r.event == "pull_request"]
    if not runs:
        return
    run = max(runs, key=lambda r: r.created)
    if run.status != "completed":
        w.at(w.now + 300, label_workflow, w, number)
        return
    if not run.full:
        run.full, run.suite = True, "full"
        w.rerun(run.id, failed_only=False)


def run_json(w: World, r: Run) -> dict:
    return {
        "id": r.id, "name": r.name, "path": f".github/workflows/{r.file}", "head_sha": r.head,
        "head_branch": r.branch, "event": r.event, "status": r.status, "conclusion": r.conclusion,
        "created_at": iso(r.created), "run_started_at": iso(r.started or r.created), "run_attempt": r.attempt,
        "updated_at": iso(r.completed or r.started or r.created),
        "html_url": f"https://github.com/{REPO}/actions/runs/{r.id}", "workflow_id": hash(r.file) % 10**6,
        "display_title": r.display or "",
        "head_repository": {"full_name": REPO},
        "check_suite_id": r.id,
        "check_suite_node_id": f"CS_{r.id}",
    }


def actions_get(w: World, seg, q, raw):
    if seg[0] == "runs" and len(seg) == 1:
        runs = list(w.runs.values())
    elif seg[0] == "workflows" and seg[2] == "runs":
        runs = [r for r in w.runs.values() if r.file == seg[1]]
    elif seg[0] == "runs" and seg[2] == "jobs":
        run = w.runs[int(seg[1])]
        return 200, {"jobs": [{k: v for k, v in j.items() if not k.startswith("_")} for j in run.jobs]}
    elif seg[0] == "runs" and seg[2] == "attempts":
        run = w.runs[int(seg[1])]
        jobs = run.attempt_jobs.get(int(seg[3]), [])
        return 200, {"jobs": [{k: v for k, v in j.items() if not k.startswith("_")} for j in jobs]}
    elif seg[0] == "jobs" and seg[2] == "logs":
        text = w.logs.get(int(seg[1]))
        return (200, text) if text is not None else (404, "Not Found")
    else:
        return 404, {}
    if "event" in q:
        runs = [r for r in runs if r.event == q["event"]]
    if "head_sha" in q:
        runs = [r for r in runs if r.head == q["head_sha"]]
    if "branch" in q:
        runs = [r for r in runs if r.branch == q["branch"]]
    if "status" in q:
        st = q["status"]
        runs = [r for r in runs if (r.status == "completed") == (st == "completed") and (st == "completed" or r.status == st)]
    if "created" in q and q["created"].startswith("<"):
        cut = q["created"][1:]
        runs = [r for r in runs if iso(r.created) < cut]
    runs.sort(key=lambda r: (r.created, r.id), reverse=True)
    per = int(q.get("per_page", 30))
    page = int(q.get("page", 1))
    return 200, {"total_count": len(runs), "workflow_runs": [run_json(w, r) for r in runs[(page - 1) * per: page * per]]}


def actions_post(w: World, role, seg, body):
    if seg[0] == "runs" and seg[2] == "cancel":
        return w.cancel_run(int(seg[1])), {}
    if seg[0] == "runs" and seg[2] == "rerun-failed-jobs":
        return w.rerun(int(seg[1]), True), {}
    if seg[0] == "runs" and seg[2] == "rerun":
        return w.rerun(int(seg[1]), False), {}
    if seg[0] == "workflows" and seg[2] == "dispatches":
        number = int(body["inputs"]["rollup"])
        delay = rng(w.seed, "approve", number, w.now).uniform(*w.p["approve_delay"]) * 60
        if w.approve_jobs_on_loop_runner:
            w.pending_approvals.append(number)
        else:
            w.at(w.now + delay, approve_job, w, number)
        return 204, None
    return 404, {}


def approve_job(w: World, number: int):
    reader = SimGitHub(w, "reader")
    approver = SimGitHub(w, "approver")
    with env(w.p["env"], DEVFLOW_APPROVER_BOT=APPROVER + "[bot]", DEVFLOW_TRAIN_LOGIN=APP_REST):
        cfg = T.Config(high_globs=[], signatures=T.parse_signatures(POLICY.get(T.SIGNATURES_FILE)),
                       codeowners=POLICY.get(T.CODEOWNERS_FILE, ""))
    try:
        T.approve_rollup(reader, approver, REQUIRED, cfg, number)
    except (RuntimeError, OSError, KeyError):
        pass


def gql(w: World, role, query, v, fault):
    if query.lstrip().startswith("mutation"):
        return gql_mutation(w, role, query, v)
    stale = fault == "stale"
    if "mergeQueue(branch" in query and "position state jump" in query:
        dev = {"target": {"oid": w.dev}}
        q = queue_view(w, stale)
        if q is None:
            return 200, {"data": {"repository": {"dev": dev, "mergeQueue": None}}}
        nodes = q[1]
        start = int(v.get("after") or 0)
        page = nodes[start: start + 100]
        return 200, {"data": {"repository": {"dev": dev, "mergeQueue": {"entries": {
            "pageInfo": {"hasNextPage": start + 100 < len(nodes), "endCursor": str(start + 100)}, "nodes": page}}}}}
    if "mergeQueue(branch" in query and "headCommit { oid }" in query:
        if not w.queue_on:
            return 200, {"data": {"repository": {"mergeQueue": None}}}
        nodes = [{"headCommit": {"oid": e.group} if e.group else None} for e in w.queue]
        return 200, {"data": {"repository": {"mergeQueue": {"entries": {
            "pageInfo": {"hasNextPage": False, "endCursor": None}, "nodes": nodes}}}}}
    if "pullRequests(states: OPEN" in query:
        prs = [p for p in sorted(w.prs.values(), key=lambda p: -p.number) if p.state == "OPEN" and T.ROLLUP_LABEL in p.labels]
        return page_of(w, prs, v, lambda p: pr_node(w, p, stale, fault), ("repository", "pullRequests"), 25)
    if "search(query" in query:
        order = (lambda p: p.number) if "sort:created-asc" in str(v.get("q")) else (lambda p: -p.number)
        prs = [p for p in sorted(w.prs.values(), key=order)
               if p.state == "OPEN" and not p.draft and T.ROLLUP_LABEL not in p.labels and w.review_decision(p) == "APPROVED"]
        found = re.search(r"created:(\S+?)\.\.(\S+)", str(v.get("q")))
        if found:
            lo, hi = (calendar.timegm(_time.strptime(x[:19], "%Y-%m-%dT%H:%M:%S")) for x in found.groups())
            prs = [p for p in prs if lo <= int(p.created) <= hi]
        count = len(prs)
        prs = prs[:1000]  # GitHub search serves 1,000 results at most
        if fault == "partial":
            prs = prs[: len(prs) // 3]
        status, out = page_of(w, prs, v, lambda p: pr_node(w, p, stale, fault), ("search",), 25)
        out["data"]["search"]["issueCount"] = count
        return status, out
    if "StatusCheckRollup" in query:
        data = {}
        i = 0
        while f"id{i}" in v:
            sha = v[f"id{i}"][4:]
            data[f"h{i}"] = {"contexts": {"pageInfo": {"hasNextPage": False, "endCursor": None},
                                          "nodes": w.contexts(sha)}} if sha in w.commits else None
            i += 1
        return 200, {"data": data}
    if "mergeQueueEntry" in query:
        out = {}
        for alias, n in GQL_ALIAS.findall(query):
            pr = w.prs.get(int(n))
            e = next((e for e in w.queue if e.pr == int(n)), None)
            out[f"pr{alias}"] = {"number": pr.number, "headRefOid": pr.head,
                                 "mergeQueueEntry": {"state": entry_state(w, e)} if e else None} if pr else None
        return 200, {"data": {"repository": out}}
    if "pullRequest(number" in query:
        out = {}
        for alias, n in GQL_ALIAS.findall(query):
            pr = w.prs.get(int(n))
            out[f"pr{alias}"] = dict(pr_node(w, pr, stale, fault), state=pr.state) if pr else None
        return 200, {"data": {"repository": out}}
    return 200, {"data": None, "errors": [{"message": "unknown query in the simulator"}]}


def page_of(w, items, v, render, path, size):
    start = int(v.get("after") or 0)
    nodes = [render(p) for p in items[start: start + size]]
    conn = {"pageInfo": {"hasNextPage": start + size < len(items), "endCursor": str(start + size)}, "nodes": nodes}
    data = conn
    for key in reversed(path):
        data = {key: data}
    return 200, {"data": data}


def entry_state(w, e):
    if e is None:
        return None
    i = w.queue.index(e)
    if e.unmergeable_at is not None:
        return "UNMERGEABLE"
    if e.passed:
        return "MERGEABLE"
    if e.group and i < w.p["queue_width"]:
        return "AWAITING_CHECKS"
    return "QUEUED"


def queue_view(w: World, stale: bool):
    """(queue on, entry nodes), now or from a snapshot minutes old."""
    if stale and len(w.queue_snapshots) > 5:
        t, entries, on = w.queue_snapshots[-1 - (h64(w.seed, "stale", int(w.now)) % min(30, len(w.queue_snapshots) - 1))]
        if not on:
            return None
        nodes = []
        for i, (n, jump, group, passed) in enumerate(entries):
            pr = w.prs[n]
            nodes.append({"position": i + 1, "state": "MERGEABLE" if passed else "AWAITING_CHECKS" if group else "QUEUED",
                          "jump": jump, "solo": False,
                          "headCommit": {"oid": group, "committedDate": iso(w.commits[group].made)} if group else None,
                          "pullRequest": {"number": n, "headRefOid": pr.head,
                                          "files": {"nodes": [{"path": f, "changeType": c} for f, c in pr.files[:100]]}}})
        return True, nodes
    if not w.queue_on:
        return None
    nodes = []
    for i, e in enumerate(w.queue):
        pr = w.prs[e.pr]
        nodes.append({"position": i + 1, "state": entry_state(w, e), "jump": e.jump, "solo": e.solo,
                      "headCommit": {"oid": e.group, "committedDate": iso(w.commits[e.group].made)} if e.group else None,
                      "pullRequest": {"number": e.pr, "headRefOid": pr.head,
                                      "files": {"nodes": [{"path": f, "changeType": c} for f, c in pr.files[:100]]}}})
    return True, nodes


def pr_node(w: World, pr: PR, stale: bool, fault) -> dict:
    head = pr.head
    state = w.rollup_state(head)
    in_q = w.in_queue(pr)
    if stale and w.queue_snapshots:
        _, entries, _ = w.queue_snapshots[-1 - (h64(w.seed, "stale", int(w.now)) % min(30, len(w.queue_snapshots)))]
        in_q = any(n == pr.number for n, *_ in entries)
    mergeable = w.mergeable(pr)
    if fault == "null" and u(w.seed, "null", pr.number, int(w.now)) < 0.3:
        mergeable = "UNKNOWN"
    return {
        "id": f"PR_{pr.number}", "number": pr.number, "title": pr.title, "body": pr.body,
        "isDraft": pr.draft, "isCrossRepository": pr.fork, "baseRefName": "dev",
        "headRefName": pr.branch, "headRefOid": head,
        "author": {"__typename": pr.author_type, "login": pr.author},
        "mergeable": mergeable, "isInMergeQueue": in_q, "reviewDecision": w.review_decision(pr),
        "changedFiles": len(pr.files),
        "autoMergeRequest": {"enabledAt": iso(pr.auto_merge)} if pr.auto_merge else None,
        "labels": {"nodes": [{"name": n} for n in sorted(pr.labels)][:50]},
        "files": {"nodes": [{"path": f, "changeType": c} for f, c in pr.files[:100]]},
        "reviews": {"nodes": pr.reviews[-50:]},
        "commits": {"nodes": [{"commit": {"oid": head, "statusCheckRollup": {"id": f"SCR_{head}", "state": state} if state else None}}]},
        "comments": {"totalCount": len(pr.comments), "nodes": pr.comments[-50:]},
        "timelineItems": {"nodes": pr.timeline[-20:]},
    }


def gql_mutation(w: World, role, query, v):
    def err(msg):
        return 200, {"data": None, "errors": [{"message": msg}]}

    number = int(v["id"][3:]) if v.get("id", "").startswith("PR_") else None
    pr = w.prs.get(number)
    if pr is None:
        return err("Could not resolve to a node")
    if "dequeuePullRequest" in query:
        e = next((e for e in w.queue if e.pr == number), None)
        if e is None:
            return err("Pull request is not in the merge queue")
        w.remove_entry(e, "manual", actor=("Bot", APP_GQL))
        return 200, {"data": {"dequeuePullRequest": {"clientMutationId": None}}}
    if "enqueuePullRequest" in query:
        if v.get("head") != pr.head:
            return err("expectedHeadOid does not match")
        if role == "app":
            w.checker.train_enqueue(pr)
        why = w.enqueue(pr, by="app")
        return err(why) if why else (200, {"data": {"enqueuePullRequest": {"clientMutationId": None}}})
    if "enablePullRequestAutoMerge" in query:
        if v.get("head") != pr.head:
            return err("expectedHeadOid does not match")
        if role == "app":
            w.checker.train_enqueue(pr, auto=True)
        if w.checks_green(pr.head) and w.mergeable(pr) == "MERGEABLE":
            return err("Pull request is in clean status")
        pr.auto_merge = w.now
        pr.automerge_consumed = False
        return 200, {"data": {"enablePullRequestAutoMerge": {"clientMutationId": None}}}
    return err("unknown mutation")


# --- API faults -------------------------------------------------------------------


def api_fault(self: World, role, method, path, body):
    for s, e, r, kind in self.api_faults:
        if s <= self.now < e and (r is None or r == role):
            if kind == "stale":
                return "stale"
            if kind in ("partial", "null"):
                return kind
            if kind == "timeout_burst":
                if u(self.seed, "tb", self.calls[role], role) < 0.05:
                    return "timeout"
                continue
            if u(self.seed, "apif", self.calls[role], role, kind) < self.p["api_p"]:
                return {"api5xx": "5xx", "api403": "403", "timeout": "timeout"}[kind]
    return None


World.api_fault = api_fault


# --- Policy files the train reads from dev ---------------------------------------

POLICY: dict = {}


def load_policy():
    root = os.path.dirname(os.path.dirname(SCRIPTS))
    for name in (T.SIGNATURES_FILE, T.CODEOWNERS_FILE, T.POLICY_FILE):
        path = os.path.join(root, name)
        if os.path.exists(path):
            with open(path) as f:
                POLICY[name] = f.read()


# --- Invariants --------------------------------------------------------------------


class Checker:
    def __init__(self, w: World):
        self.w = w
        self.violations: list = []
        self.comments: dict = {}
        self.membership: dict = {}  # rollup branch -> {pr}
        self.labels: dict = {}
        self.seen: set = set()
        self.tick_started = 0.0
        self.calls_per_tick: list = []
        self.closes: dict = {}
        self.splits: dict = {}
        self.unpaused_since = None
        self.last_open = 0.0

    def flag(self, inv, key, detail, sev):
        if (inv, key) in self.seen:
            return
        self.seen.add((inv, key))
        self.violations.append({"inv": inv, "t": round(self.w.now - EPOCH0), "key": key, "detail": detail, "sev": sev})

    # I1: every landing tree had a green required run on that exact tree.
    def landing(self, sha, entry, how):
        w = self.w
        green = False
        for run_sha in [sha] + ([entry.group] if entry else []):
            runs = [r for r in w.runs.values() if r.head == run_sha and r.wf in ("backend", "e2e", "lint")]
            by = {}
            for r in runs:
                by.setdefault(r.wf, []).append(r)
            if all(any(r.status == "completed" and r.conclusion == "success" for r in by.get(k, [])) for k in ("backend", "e2e", "lint")):
                green = True
        if not green:
            # A green run on another commit with the same tree also counts.
            for r in w.runs.values():
                if r.status == "completed" and r.conclusion == "success" and r.wf == "backend" and r.head in w.commits and w.same_tree(r.head, sha):
                    green = True
                    break
        if not green:
            self.flag("I1", f"land:{sha[-6:]}", f"{how} landing {sha[-8:]} has no green required run on its tree", "critical")
        bad = w.truth(sha, "full", -1)
        if bad:
            w.stats["red_landed"] += 1
            if any(c[0] in ("red", "pair") for c in bad.values()):
                w.stats["ee_escapes"] += 1

    def merged(self, pr, idx, how):
        w = self.w
        if pr.rollup:
            return
        w.stats["landed"] += 1
        w.stats["landed_" + how] = w.stats.get("landed_" + how, 0) + 1
        w.landed_prs[pr.number] = w.now

    def closed(self, pr):
        self.membership.pop(pr.branch, None)

    # I4: a pull request in at most one open rollup; never a fork or held one.
    def rollup_member(self, pr_n, head, branch):
        w = self.w
        pr = w.prs.get(pr_n)
        if pr is None:
            return
        if pr.fork or pr.labels & set(HOLDS):
            self.flag("I4", f"held:{pr_n}:{branch[-10:]}", f"#{pr_n} (fork={pr.fork}, labels={sorted(pr.labels & set(HOLDS))}) merged into rollup {branch}", "high")
        self.membership.setdefault(branch, set()).add(pr_n)
        w.rounds[pr_n] = w.rounds.get(pr_n, 0) + 1
        w.progress[pr_n] = w.now

    def rollup_opened(self, pr):
        w = self.w
        self.last_open = w.now
        if w.base_red_open(before=self.tick_started):
            self.flag("I7b", f"open-while-red:{pr.number}", f"rollup #{pr.number} opened while base-red was open before the tick read it", "medium")

    # I2: train:red only on a member whose own code is red on dev.
    def label_added(self, role, pr, name):
        w = self.w
        if role != "app" or pr is None:
            return
        if name == T.RED_LABEL:
            causes = self.red_causes(pr)
            own = any(c[0] == "red" and c[1] == pr.number for c in causes) or any(
                c[0] == "pair" and pr.number in c[1] for c in causes)
            if not own:
                green = w.green_on_dev(pr.head)
                if green:
                    kinds = sorted({c[0] for c in causes}) or ["unknown"]
                    self.flag("I2", f"red:{pr.number}:{pr.head[-6:]}",
                              f"#{pr.number} labelled train:red; its code is green on dev; the red came from {kinds}", "critical")

    def red_causes(self, pr) -> list:
        """Causes of the newest failed jobs on any open rollup or queue group holding this head."""
        w = self.w
        out = []
        for run in sorted(w.runs.values(), key=lambda r: -r.created)[:400]:
            if run.conclusion in ("failure", "cancelled", "timed_out") and run.event in ("pull_request", "merge_group"):
                if run.head == pr.head or (w.commits.get(run.head) and pr.head in w.commits[run.head].anc):
                    for j in run.jobs:
                        if j.get("_cause"):
                            out.append(j["_cause"])
                    if out:
                        return out
        return out

    # I9: a forced solo enters the queue only after its full run passed.
    def train_enqueue(self, pr, auto=False):
        w = self.w
        if pr.rollup or pr.fork:
            return
        runs = [r for r in w.runs.values() if r.head == pr.head and r.wf == "backend" and r.event == "pull_request"]
        run = max(runs, key=lambda r: (r.started or r.created), default=None)
        ok = run is not None and run.status == "completed" and run.conclusion == "success" and run.full
        if not ok:
            self.flag("I9", f"solo:{pr.number}:{pr.head[-6:]}", f"#{pr.number} sent to the queue alone without a green full run on its head", "critical")

    def comment(self, number, body, role, edit=False):
        if body.startswith("Closed"):
            why = re.sub(r"#\d+|\[[\d, \[\]]*\]|\d+ min|`[^`]*`", "N", body)[:90]
            self.closes[why] = self.closes.get(why, 0) + 1
        if edit:
            return
        pr = self.w.prs.get(number)
        # Per head: "once per head" comments repeat legitimately on a new head.
        key = (number, pr.head if pr else None, re.sub(r"\d{4}-\d\d-\d\dT[\d:]+Z|\(\d+ min\)", "", body)[:200])
        self.comments[key] = self.comments.get(key, 0) + 1
        if self.comments[key] == 4:
            self.flag("I6", f"spam:{number}:{h64(key[2]) % 10**6}", f"#{number} got the same comment 4 times on one head: {key[2][:90]!r}", "medium")

    def after_tick(self, result, calls):
        w = self.w
        self.calls_per_tick.append(calls)
        # I4 in the train's own view: a member listed by two open rollups.
        seen = {}
        for pr in w.prs.values():
            if pr.rollup and pr.state == "OPEN":
                for n in self.membership.get(pr.branch, ()):
                    if n in seen:
                        self.flag("I4", f"dup:{n}", f"#{n} in open rollups #{seen[n]} and #{pr.number}", "medium")
                    seen[n] = pr.number
        # I7: with no base-red open and dev green, the pause ends.
        closed_before = all(i["state"] == "closed" and i["closed"] < self.tick_started
                            for i in w.issues.values() if i["number"] in (result or {}).get("paused_by", []))
        if result and result.get("paused_by") and closed_before and not w.base_red_open():
            self.flag("I7", f"stale-pause:{int(w.now // 600)}", "the tick paused on base-red issues that are closed", "high")


# --- The train loop under the simulator --------------------------------------------


class Shim:
    """devflow_train.time: the world's clock (runner clock = world + skew)."""

    def __init__(self, w: World):
        self.w = w
        self.strptime = _time.strptime

    def time(self):
        return self.w.now + self.w.skew

    def monotonic(self):
        return self.w.now

    def gmtime(self, secs=None):
        return _time.gmtime(self.time() if secs is None else secs)

    def strftime(self, fmt, t=None):
        return _time.strftime(fmt, t if t is not None else self.gmtime())

    def sleep(self, s):
        self.w.advance(s)
        if self.w.now >= self.w.horizon:
            raise StopSim


@contextlib.contextmanager
def env(base: dict, **extra):
    old = dict(os.environ)
    os.environ.clear()
    os.environ.update({k: v for k, v in old.items() if not k.startswith("DEVFLOW_") and k not in ("SLACK_WEBHOOK_URL", "GITHUB_STEP_SUMMARY")})
    os.environ.update(base)
    os.environ.update(extra)
    try:
        yield
    finally:
        os.environ.clear()
        os.environ.update(old)


class FakeMinter:
    def __init__(self, *a, **k):
        self.minted = 1

    def get(self):
        return "app-token"

    def revoke(self):
        pass


class Sink(io.TextIOBase):
    def __init__(self, w):
        self.w, self.tail = w, []

    def write(self, s):
        if "::error" in s or "Traceback" in s:
            self.tail.append(s[:300])
            self.tail = self.tail[-50:]
        return len(s)


def drive(w: World):
    """Run the real run_cmd loop until the horizon; restart it as the
    workflow does: after a clean end (dispatch), or after a crash only when a
    later push to dev starts a run."""
    real_tick = T.tick
    real_gh = T.GitHub

    def gh_factory(token, repo):
        return SimGitHub(w, "app" if token == "app-token" else "reader", token, repo)

    def tick(reader, required, cfg, live, breaker=None, file_trips=False):
        w.checker.tick_started = w.now
        before = (w.calls["reader"], w.calls["app"])
        w.loop_live = live
        try:
            result = real_tick(reader, required, cfg, live, breaker, file_trips)
        except (RuntimeError, OSError):
            w.stats["tick_fail"] += 1
            raise
        finally:
            w.stats["ticks"] += 1
        calls = (w.calls["reader"] - before[0], w.calls["app"] - before[1])
        w.checker.after_tick(result, calls)
        w.last_result = result
        return result

    patches = [(T, "tick", tick), (T, "GitHub", gh_factory), (T, "AppToken", FakeMinter),
               (T, "time", Shim(w)), (T, "devflow_tick", None)]
    saved = [(mod, name, getattr(mod, name)) for mod, name, _ in patches]
    for mod, name, val in patches:
        setattr(mod, name, val)
    sink = Sink(w)
    w.sink = sink
    try:
        with contextlib.redirect_stdout(sink), env(w.p["env"], REPO=REPO, GH_TOKEN="reader-token", TRAIN_APP_ID="1",
                                                   TRAIN_APP_PRIVATE_KEY="k", DEVFLOW_TRAIN_LOGIN=APP_REST,
                                                   DEVFLOW_APPROVER_BOT=APPROVER + "[bot]"):
            while w.now < w.horizon:
                w.stats["loops"] += 1
                w.loop_active = True
                args = T.parse_args(["tick", "--mode", "live", "--loop-minutes", str(w.p["loop_minutes"]),
                                     "--interval", str(w.p["tick_interval"])])
                crashed = False
                try:
                    T.run_cmd(args)
                except StopSim:
                    break
                except Exception as err:  # noqa: BLE001 - the job fails; the sim records it
                    crashed = True
                    w.stats["loop_deaths"] += 1
                    w.checker.flag("I12", f"loop-death:{w.stats['loop_deaths']}",
                                   f"the loop ended on {type(err).__name__}: {str(err)[:160]}", "high")
                w.loop_active = False
                gap_start = w.now
                drain_approvals(w)
                if crashed:
                    # Only a later push to dev starts the next run.
                    nxt = w.dev
                    while w.dev == nxt and w.now < w.horizon:
                        w.advance(60)
                    w.stats["dead_minutes"] = w.stats.get("dead_minutes", 0) + (w.now - gap_start) / 60
                delay = rng(w.seed, "restart", w.stats["loops"]).uniform(*w.p["restart_delay"]) * 60
                delay += w.starve_extra()
                w.advance(delay)
                if w.now >= w.horizon:
                    break
                w.apply_vars()
    except StopSim:
        pass
    finally:
        for mod, name, val in saved:
            setattr(mod, name, val)


def drain_approvals(w: World):
    """Approve jobs queued behind the loop's one runner run when it frees."""
    pend, w.pending_approvals = w.pending_approvals, []
    for n in pend:
        w.at(w.now + 30, approve_job, w, n)


def starve_extra(self: World) -> float:
    for f in self.sc.faults:
        if f["kind"] == "starve" and f["t"] + EPOCH0 <= self.now < f["t"] + EPOCH0 + 3600:
            return 30 * 60
    return 0.0


def apply_vars(self: World):
    for f in self.sc.faults:
        if f["kind"] == "vars" and f["t"] + EPOCH0 <= self.now and not f.get("_done"):
            f["_done"] = True
            r = rng(self.seed, "vars", f["k"])
            self.p["env"]["DEVFLOW_TRAIN_MAX_BATCH"] = str(r.choice([4, 6, 8, 10]))
            self.p["env"]["DEVFLOW_TRAIN_MAX_ROLLUPS"] = str(r.choice([2, 4, 6]))
            self.p["env"]["DEVFLOW_TRAIN_CULPRIT_MODE"] = r.choice(["off", "log", "on"])
            os.environ.update(self.p["env"])


World.starve_extra = starve_extra
World.apply_vars = apply_vars
World.pending_approvals = []


# --- Actors: inflow, people, faults ---------------------------------------------------


def new_pr(w: World, tpl_i: int, ready_now: bool = False, real: bool = False):
    p, sc = w.p, w.sc
    tpl = sc.templates[tpl_i % len(sc.templates)]
    n = w.next_number
    w.next_number += 1
    r = rng(w.seed, "pr", n)
    cid = f"{n}.1"
    red = None
    if r.random() < p["p_red"]:
        test_file = next((f for f, _ in tpl["files"] if "/tests/test_" in f and f.startswith("futureagi/")), None)
        if test_file is None:
            app = next((f.split("/")[1] for f, _ in tpl["files"] if f.startswith("futureagi/") and f.count("/") >= 2), "tfc")
            test_file = f"futureagi/{app}/tests/test_x{n}.py"
        test = test_file[len("futureagi/"):] + "::test_it"
        red = {"job": f"pytest shard {1 + r.randrange(3)}", "test": test, "ee": r.random() < p["p_red_ee_only"],
               "dev_after": len(w.dev_tips) - 1}
    w.changes[cid] = Change(cid, n, red, tpl_i % len(sc.templates), stale=real and bool(tpl.get("conflicts_dev")))
    head = w.make_commit([w.dev], f"#{n}", add=[cid])
    files = [(f, c) for f, c in tpl["files"]]
    labels = [l for l in tpl.get("labels", []) if l in HOLDS or l.startswith("ci:")] if real else []
    if not real and r.random() < p["p_hold_label"]:
        labels.append("needs-human")
    fork = tpl.get("fork", False) if real or tpl.get("number") else r.random() < p["p_fork"]
    if not tpl.get("number") and r.random() < p["p_high"]:
        files.append((".github/workflows/x.yml" if r.random() < 0.5 else "scripts/x.sh", "MODIFIED"))
    if not tpl.get("number") and r.random() < p["p_migration"]:
        app = tpl.get("app") or "tracer"
        num = h64(w.seed, "mig", n) % 3 + 40 if r.random() < 0.3 else 100 + n
        files.append((f"futureagi/{app}/migrations/{num:04d}_m{n}.py", "ADDED"))
    pr = PR(n, author=HUMANS[h64(w.seed, "author", n) % len(HUMANS)], head=head, files=files, labels=labels,
            fork=fork, tpl=tpl_i % len(sc.templates), created=w.now, full=r.random() > p["p_metrics_scoped"])
    pr.title = tpl.get("title") or pr.title
    w.prs[n] = pr
    w.refs[pr.branch] = head
    w.start_runs(head, "pull_request", pr.branch, pr=n, full=pr.full)
    if ready_now:
        w.approve_pr(n, head)
    else:
        delay = r.uniform(*p["review_minutes"]) * 60
        w.at(w.now + delay, w.approve_pr, n, head)
    return pr


def inflow(w: World):
    if w.now >= w.active_end:
        return
    w.inflow_i = getattr(w, "inflow_i", 0) + 1
    new_pr(w, h64(w.seed, "tplpick", w.inflow_i))
    gap = rng(w.seed, "gap", w.inflow_i).expovariate(w.p["inflow_per_day"] / 86400)
    w.at(w.now + gap, inflow, w)


def authors(w: World):
    """Authors react: fix a red head, rebase a conflicting one, renumber a clash."""
    for pr in list(w.prs.values()):
        if pr.state != "OPEN" or pr.rollup:
            continue
        key = (pr.number, pr.version)
        if getattr(w, "reacted", None) is None:
            w.reacted = set()
        if key in w.reacted:
            continue
        if T.RED_LABEL in pr.labels:
            w.reacted.add(key)
            if u(w.seed, "fix", pr.number, pr.version) < w.p["p_fix_red"]:
                hrs = rng(w.seed, "fixh", pr.number, pr.version).uniform(*w.p["fix_hours"])
                w.at(w.now + hrs * 3600, w.push_head, pr, True, True)
        elif any(r.head == pr.head and r.event == "pull_request" and r.status == "completed"
                 and r.conclusion != "success" and r.id == max(x.id for x in w.runs.values() if x.head == pr.head and x.wf == r.wf)
                 for r in w.runs.values() if r.pr == pr.number):
            # An author re-runs a red run on the same head (infra, flake).
            w.reacted.add(key)
            for r in [r for r in w.runs.values() if r.pr == pr.number and r.head == pr.head and r.status == "completed" and r.conclusion != "success"]:
                w.at(w.now + rng(w.seed, "authrr", r.id).uniform(1800, 10800), author_rerun, w, r.id, pr.head)
        elif w.mergeable(pr) == "CONFLICTING" or "train:migration-clash" in pr.labels:
            w.reacted.add(key)
            hrs = rng(w.seed, "rebase", pr.number, pr.version).uniform(*w.p["rebase_hours"])
            w.at(w.now + hrs * 3600, rebase_fix_clash, w, pr)
    w.at(w.now + 600, authors, w)


def author_rerun(w: World, rid: int, head: str):
    run = w.runs[rid]
    pr = w.prs.get(run.pr)
    if pr and pr.state == "OPEN" and pr.head == head and run.status == "completed" and run.conclusion != "success":
        w.rerun(rid, failed_only=True)
        w.reacted.discard((pr.number, pr.version))


def rebase_fix_clash(w: World, pr: PR):
    if pr.state != "OPEN":
        return
    pr.files = [(f if "/migrations/" not in f else re.sub(r"/(\d{4})_", f"/{200 + pr.number % 9000:04d}_", f), c) for f, c in pr.files]
    pr.labels.discard("train:migration-clash")
    w.push_head(pr, True)


def apply_fault(w: World, f: dict):
    kind, x, y = f["kind"], f["x"], f["y"]
    open_prs = [p for p in sorted(w.prs.values(), key=lambda p: p.number) if p.state == "OPEN"]
    members = [p for p in open_prs if not p.rollup]
    rollups = [p for p in open_prs if p.rollup]

    def pick(items):
        return items[int(x * len(items)) % len(items)] if items else None

    if kind == "wipe":
        dur = f.get("dur") or rng(w.seed, "wipe", f["k"]).uniform(*w.p["f_wipe_min"]) * 60
        for e in list(w.queue):
            w.invalidate(e)
            pr = w.prs[e.pr]
            if e.by == "auto":
                pr.automerge_consumed = not w.p["automerge_requeue_after_wipe"]
        w.queue = []
        w.queue_on = False
        w.at(w.now + dur, queue_back, w)
    elif kind in ("base_real",):
        dur = f.get("dur") or rng(w.seed, "br", f["k"]).uniform(*w.p["f_base_real_min"]) * 60
        wf, job = f.get("wf") or ("backend" if y < 0.5 else "e2e"), f.get("job") or ("plan" if y < 0.5 else "e2e harness")
        w.env_breaks.append((w.now, w.now + dur, wf, job))
        for i in range(f.get("issues", 1)):
            w.at(w.now + 600 + i * 1800, breaker_file, w, job, w.now + dur)
    elif kind == "base_false":
        dur = rng(w.seed, "bf", f["k"]).uniform(*w.p["f_base_false_min"]) * 60
        n = w.file_issue(f"Base looks red: Backend terminal inventory qualification", ["base-red"])
        w.at(w.now + dur, close_issue, w, n)
    elif kind == "push":
        pr = pick([p for p in members if any(p.number in m for m in w.checker.membership.values()) or w.in_queue(p)] or members)
        if pr:
            w.push_head(pr, rebase=y < 0.3)
    elif kind == "enqueue":
        pr = pick([p for p in members if w.review_decision(p) == "APPROVED" and not w.in_queue(p)])
        if pr:
            w.enqueue(pr, by="person")
    elif kind == "jump":
        pr = pick([p for p in members if w.review_decision(p) == "APPROVED" and not w.in_queue(p)])
        if pr:
            w.enqueue(pr, by="person", jump=True)
    elif kind == "dequeue":
        e = pick([e for e in w.queue if w.prs[e.pr].rollup]) if w.queue else None
        if e:
            w.remove_entry(e, "manual", actor=("User", "maria"))
    elif kind == "hold":
        pr = pick(members)
        if pr:
            if "train:hold" in pr.labels:
                pr.labels.discard("train:hold")
            else:
                pr.labels.add("train:hold")
                w.at(w.now + rng(w.seed, "unhold", f["k"]).uniform(600, 7200), unhold, w, pr.number)
    elif kind == "dismiss":
        pr = pick([p for p in members if w.review_decision(p) == "APPROVED"])
        if pr:
            for r in pr.reviews:
                if r["state"] == "APPROVED":
                    r["state"] = "DISMISSED"
            w.at(w.now + rng(w.seed, "reapp", f["k"]).uniform(600, 5400), w.approve_pr, pr.number, pr.head)
    elif kind == "close":
        pr = pick(members)
        if pr:
            pr.state = "CLOSED"
    elif kind in ("api5xx", "api403", "timeout", "partial", "stale", "null"):
        dur = rng(w.seed, "apiw", kind, f["k"]).uniform(*w.p["api_window_min"]) * 60
        role = ["reader", "app", None][int(y * 3)]
        w.api_faults.append((w.now, w.now + dur, role, kind))
    elif kind == "timeout_burst":
        w.api_faults.append((w.now, w.now + f["dur"], None, "timeout_burst"))
    elif kind == "ghost":
        live = [r for r in w.runs.values() if r.status != "completed" and r.event in ("merge_group", "pull_request")]
        run = pick(live)
        if run:
            run.ghost = True
    elif kind == "starve_approve":
        w.approve_jobs_on_loop_runner = True
        w.at(w.now + f["dur"], unstarve, w)
    elif kind == "overlap":
        w.overlap_until = w.now + 600
        w.at(w.now + 30, ghost_loop_tick, w)
    elif kind == "skew":
        w.skew = (y - 0.5) * 600
        w.at(w.now + 3600, setattr, w, "skew", 0.0)


def unstarve(w: World):
    w.approve_jobs_on_loop_runner = False
    drain_approvals(w)


def unhold(w: World, n: int):
    pr = w.prs.get(n)
    if pr:
        pr.labels.discard("train:hold")


def queue_back(w: World):
    w.queue_on = True
    w.queue_step()


def breaker_file(w: World, job: str, until: float):
    n = w.file_issue(f"Base looks red: {job}", ["base-red"])
    w.at(max(until, w.now) + 900, close_issue, w, n)


def close_issue(w: World, n: int):
    i = w.issues.get(n)
    if i and i["state"] == "open":
        i["state"], i["closed"] = "closed", w.now
        if not w.base_red_open():
            w.checker.unpaused_since = w.now


def ghost_loop_tick(w: World):
    """A second live loop (overlap during a restart): its own Live memory,
    ticking every 90 s while the overlap lasts, interleaved with the first."""
    if w.now > w.overlap_until or not w.loop_active:
        w.ghost_live = None
        return
    if w.ghost_live is None:
        with env(w.p["env"], DEVFLOW_TRAIN_LOGIN=APP_REST, DEVFLOW_APPROVER_BOT=APPROVER + "[bot]"):
            cfg = T.Config(high_globs=[], signatures=T.parse_signatures(POLICY.get(T.SIGNATURES_FILE)),
                           codeowners=POLICY.get(T.CODEOWNERS_FILE, ""))
        w.ghost_cfg = cfg
        w.ghost_live = T.Live(REPO, SimGitHub(w, "app"), SimGitHub(w, "reader"), cfg)
    try:
        T.tick(w.ghost_live.actions, REQUIRED, w.ghost_cfg, w.ghost_live)
    except (RuntimeError, OSError, KeyError):
        pass
    w.at(w.now + w.p["tick_interval"], ghost_loop_tick, w)


# --- Running one world -----------------------------------------------------------------


def simulate(seed: int, params: Params, data: dict | None = None, faults: list | None = None,
             incident: bool = False, keep: list | None = None) -> dict:
    load_policy()
    sc = Scenario(seed, params, data, faults, incident)
    w = World(seed, params, sc)
    w.pending_approvals = []
    # Interaction reds: pairs of pull requests red only together.
    t0 = _time.time()
    if data:
        # Every approved pull request into dev on 8 Dec, as it was: its files,
        # labels, fork flag and real conflicts (with dev and with each other).
        for i in range(len(sc.templates)):
            new_pr(w, i, ready_now=True, real=True)
    else:
        for i in range(params["initial_ready"]):
            new_pr(w, h64(seed, "init", i), ready_now=True)
    n_expected = int(params["inflow_per_day"] * params["days_active"] * 1.3) + params["initial_ready"] + 100
    numbers = list(range(1000, 1000 + n_expected))
    r = rng(seed, "pairs")
    k = poisson(r, params["p_pair"] * len(numbers))
    for i in range(k):
        a, b = sorted(r.sample(numbers, 2))
        sc.pairs.append((a, b, f"pytest shard {1 + i % 3}", f"tfc/tests/test_pair_{a}_{b}.py::test_together"))
    w.at(w.now + 1, inflow, w)
    w.at(w.now + 60, w.snapshot_queue)
    w.at(w.now + 60, w.automerge_step)
    w.at(w.now + 600, authors, w)
    for f in sc.faults:
        w.at(EPOCH0 + f["t"], apply_fault, w, f)
    drive(w)
    if keep is not None:
        keep.append(w)
    return report(w, _time.time() - t0)


def stuck_at_end(w: World) -> list:
    """I3: open, approved, truly green on dev, not held, not red-labelled and
    ready for longer than the quiet phase allows: should have landed."""
    out = []
    res = getattr(w, "last_result", None) or {}
    excluded = res.get("excluded", {})
    bound = min(6 * 3600, w.p["days_quiet"] * 86400 * 0.6)
    for pr in sorted(w.prs.values(), key=lambda p: p.number):
        if pr.state != "OPEN" or pr.rollup or pr.draft:
            continue
        if pr.labels & set(HOLDS) or T.RED_LABEL in pr.labels or w.review_decision(pr) != "APPROVED":
            continue
        if not w.checks_green(pr.head) or w.rollup_state(pr.head) != "SUCCESS":
            continue
        if not w.green_on_dev(pr.head):
            continue
        # Held by a rule a person settles, by design: counted, not flagged.
        if any(f in T.RELEASE_PLEASE_FILES for f, _ in pr.files):
            continue
        sends = sum(c["body"].count(f"devflow-train:solo pr={pr.number} sha={pr.head}") for c in pr.comments)
        if sends >= getattr(T, "SOLO_TRIES", 1):
            # Sent alone SOLO_TRIES times on this head: a person decides. Fewer,
            # and a solo out of the queue is stuck (I3): the train re-sends it.
            w.stats["solo_parked"] = w.stats.get("solo_parked", 0) + 1
            continue
        # Landable on this head for `bound` with no progress (no new rollup
        # took it): starvation, not a backlog that still moves.
        if w.now - max(w.commits[pr.head].made, w.progress.get(pr.number, 0)) < bound:
            w.stats["backlog_end"] = w.stats.get("backlog_end", 0) + 1
            continue
        out.append((pr.number, str(excluded.get(pr.number, "eligible or in a rollup"))[:120]))
    return out


def stuck_rollups(w: World) -> list:
    """I3b: an open rollup older than 4 h that the last tick only waits on,
    with the state of its own runs, so a stuck one names its cause."""
    res = getattr(w, "last_result", None) or {}
    acts = {a["rollup"]: a for a in res.get("rollup_actions", [])}
    out = []
    if w.now - w.checker.tick_started > 900:
        return out  # the loop is down: I12 explains it
    for pr in sorted(w.prs.values(), key=lambda p: p.number):
        if not pr.rollup or pr.state != "OPEN" or w.now - pr.created < 4 * 3600:
            continue
        act = acts.get(pr.number) or {}
        if act.get("action") not in ("wait", "hold", None) or w.in_queue(pr):
            continue
        runs = sorted({f"{x.wf}={x.conclusion or x.status}" for x in w.runs.values() if x.head == pr.head and x.wf in ("backend", "e2e", "lint")})
        out.append((pr.number, round((w.now - pr.created) / 3600, 1), act.get("why"), runs))
    return out


def report(w: World, wall: float) -> dict:
    for n, age, why, runs in stuck_rollups(w):
        kind = ("startup_failure" if any("startup_failure" in r for r in runs) else
                "cancelled" if any("cancelled" in r or "timed_out" in r for r in runs) else "other")
        w.checker.flag("I3b", f"rollup:{kind}:{n}", f"rollup #{n} open {age} h, last action wait ({why}); runs {runs}", "high")
    for n, why in stuck_at_end(w):
        w.checker.flag("I3", f"stuck:{n}", f"#{n} approved and green on dev, not landed by the end: {why}", "high")
    cpt = w.checker.calls_per_tick or [(0, 0)]
    reader = sorted(c[0] for c in cpt)
    app = sorted(c[1] for c in cpt)
    hours = max(1e-9, (w.now - EPOCH0) / 3600)
    peak_reader = max((v for (role, _), v in w.hour_calls.items() if role == "reader"), default=0)
    peak_app = max((v for (role, _), v in w.hour_calls.items() if role == "app"), default=0)
    s = w.stats
    landed = max(1, s["landed"])
    return {
        "seed": w.seed, "scale": w.p["scale"], "inflow": w.p["inflow_per_day"], "wall_s": round(wall, 1),
        "violations": w.checker.violations,
        "faults": len(w.sc.faults),
        "metrics": {
            "landed": s["landed"], "landed_per_hour": round(s["landed"] / hours, 2),
            "via_rollup": s.get("landed_rollup", 0), "solo": s.get("landed_solo", 0),
            "person": s.get("landed_person", 0), "direct": s.get("landed_direct", 0),
            "closes": dict(sorted(w.checker.closes.items(), key=lambda kv: -kv[1])[:12]),
            "rollups": s["rollups"], "rounds_per_landing": round(sum(w.rounds.get(n, 0) for n in w.landed_prs) / landed, 2),
            "builds_per_landing": round((s["rollup_runs"] + s["queue_builds"]) / landed, 2),
            "prs_per_entry": round(s["landed"] / max(1, s["entries"]), 2),
            "ticks": s["ticks"], "tick_fail": s["tick_fail"], "loop_deaths": s["loop_deaths"],
            "dead_minutes": round(s.get("dead_minutes", 0)), "solo_parked": s.get("solo_parked", 0), "backlog_end": s.get("backlog_end", 0), "red_landed": s["red_landed"],
            "calls_per_tick_reader_p50_max": [reader[len(reader) // 2], reader[-1]],
            "calls_per_tick_app_p50_max": [app[len(app) // 2], app[-1]],
            "peak_calls_per_hour": {"reader": peak_reader, "app": peak_app},
            "open_at_end": sum(1 for p in w.prs.values() if p.state == "OPEN" and not p.rollup),
            "created": sum(1 for p in w.prs.values() if not p.rollup),
        },
        "trace": w.trace.hexdigest()[:16],
        "tail": w.sink.tail[-5:] if hasattr(w, "sink") else [],
    }


# --- Shrinking ---------------------------------------------------------------------------


def kind_of(v: dict) -> str:
    parts = v["key"].split(":")
    return v["inv"] + ":" + (parts[1] if v["inv"] == "I3b" else parts[0])


def signature(res: dict, inv: str) -> set:
    return {kind_of(v) for v in res["violations"] if kind_of(v) == inv or v["inv"] == inv}


def shrink(seed: int, params: Params, inv: str, data=None, budget: int = 40) -> dict:
    """ddmin over the fault list: the smallest list that still violates `inv`."""
    full = Scenario(seed, params, data).faults
    target = simulate(seed, params, data, faults=[dict(f) for f in full])
    if not signature(target, inv):
        return {"seed": seed, "inv": inv, "reproduced": False}
    faults, n, runs = full, 2, 1
    while len(faults) >= 2 and runs < budget:
        chunk = max(1, len(faults) // n)
        reduced = False
        for i in range(0, len(faults), chunk):
            trial = faults[:i] + faults[i + chunk:]
            runs += 1
            res = simulate(seed, params, data, faults=[dict(f) for f in trial])
            if signature(res, inv):
                faults, n, reduced = trial, max(n - 1, 2), True
                break
            if runs >= budget:
                break
        if not reduced:
            if n >= len(faults):
                break
            n = min(len(faults), n * 2)
    final = simulate(seed, params, data, faults=[dict(f) for f in faults])
    return {"seed": seed, "inv": inv, "reproduced": True, "faults": faults, "runs": runs,
            "violations": [v for v in final["violations"] if kind_of(v) == inv or v["inv"] == inv][:3]}


# --- CLI -----------------------------------------------------------------------------------


def parse_seeds(text: str) -> list:
    out = []
    for part in text.split(","):
        if "-" in part:
            a, b = part.split("-")
            out += list(range(int(a), int(b) + 1))
        else:
            out.append(int(part))
    return out


def job(args):
    seed, scale, inflow, days, data_path, extra = args
    data = json.load(open(data_path)) if data_path else None
    extra = dict(extra)
    env_over = extra.pop("env_over", {})
    p = Params(scale, inflow_per_day=inflow, days_active=days, **extra)
    p["env"].update(env_over)
    try:
        res = simulate(seed, p, data)
    except Exception as err:  # noqa: BLE001 - a simulator crash is a result, never a silent hole
        import traceback
        res = {"seed": seed, "scale": scale, "inflow": inflow, "crash": f"{type(err).__name__}: {err}",
               "tb": traceback.format_exc()[-1500:], "violations": [], "metrics": {}}
    return res


def compact(res: dict, tag: str) -> dict:
    m = res.get("metrics") or {}
    kinds: dict = {}
    for v in res.get("violations", []):
        k = kind_of(v)
        if k not in kinds:
            kinds[k] = [0, v["sev"], v["t"], v["detail"][:170]]
        kinds[k][0] += 1
    keep = ("landed", "created", "landed_per_hour", "via_rollup", "solo", "person", "direct", "rollups",
            "rounds_per_landing", "builds_per_landing", "prs_per_entry", "ticks", "tick_fail", "loop_deaths",
            "dead_minutes", "solo_parked", "backlog_end", "open_at_end", "red_landed",
            "calls_per_tick_reader_p50_max", "calls_per_tick_app_p50_max", "peak_calls_per_hour", "closes")
    return {"tag": tag, "seed": res.get("seed"), "scale": res.get("scale"), "inflow": res.get("inflow"),
            "wall": res.get("wall_s"), "crash": res.get("crash"), "tb": (res.get("tb") or "")[-400:],
            "m": {k: m.get(k) for k in keep}, "v": kinds}


def vm_job(args):
    tag, seed, scale, inflow, days, quiet, fix, data_path = args
    extra = {"days_quiet": quiet, "fix_loop": bool(fix)}
    res = job((seed, scale, inflow, days, data_path, extra))
    return compact(res, tag)


def whatif_job(args):
    seed, inflow, rollups, batch, data_path = args
    extra = {"days_quiet": 1.0, "fix_loop": True,
             "env_over": {"DEVFLOW_TRAIN_MAX_ROLLUPS": str(rollups), "DEVFLOW_TRAIN_MAX_BATCH": str(batch)}}
    res = job((seed, 1.0, inflow, 2.0, data_path, extra))
    return compact(res, f"whatif rollups={rollups} batch={batch}")


def whatif(a):
    import multiprocessing
    work = [(seed, float(fl), r, b, a.data) for fl in (1000, 400, 155) for r in (4, 8, 12) for b in (8, 12)
            for seed in range(3)]
    with multiprocessing.Pool(a.jobs, maxtasksperchild=1) as pool:
        for res in pool.imap_unordered(whatif_job, work):
            print("CHAOS " + json.dumps(res, default=str, separators=(",", ":")), flush=True)
    print("CHAOS-DONE", flush=True)


def vm_incident(args):
    seed, fix, data_path = args
    data = json.load(open(data_path)) if data_path else None
    p = Params(1.0, inflow_per_day=155, days_active=0.75, days_quiet=0.5, fix_loop=bool(fix))
    p["env"]["DEVFLOW_TRAIN_MAX_QUEUED_ROLLUPS"] = "12"
    try:
        res = simulate(seed, p, data, incident=True)
    except Exception as err:  # noqa: BLE001
        import traceback
        res = {"seed": seed, "crash": repr(err), "tb": traceback.format_exc()[-1500:], "violations": [], "metrics": {}}
    res["scale"], res["inflow"] = 1.0, 155
    return compact(res, f"incident fix={fix}")


def vm_shrink(args):
    tag, seed, scale, inflow, days, quiet, fix, data_path, target, budget = args
    data = json.load(open(data_path)) if data_path else None
    p = Params(scale, inflow_per_day=inflow, days_active=days, days_quiet=quiet, fix_loop=bool(fix))
    try:
        out = shrink(seed, p, target, data, budget)
    except Exception as err:  # noqa: BLE001
        out = {"crash": repr(err)}
    out.update(tag=tag, target=target, scale=scale, inflow=inflow, fix=fix, days=days)
    return out


def vm(a):
    """The whole campaign on one machine; compact CHAOS lines on stdout."""
    import multiprocessing
    data = a.data
    if a.post:
        # The train with the chaos fixes: one variant, tagged "post".
        hunt = [("hunt post", seed, float(sc), float(fl), 1.0, 1.0, 0, data)
                for sc in (1, 5, 20) for fl in (155, 400) for seed in range(a.hunt_seeds)]
        curve = [("curve post", seed, float(sc), float(fl), 2.0, 1.0, 0, data)
                 for fl in (2000, 1000, 400, 155) for sc in (0, 1, 5, 20) for seed in range(a.curve_seeds)]
    else:
        hunt = [(f"hunt fix={fix}", seed, float(sc), float(fl), 1.0, 1.0, fix, data)
                for fix in (0, 1) for sc in (1, 5, 20) for fl in (155, 400) for seed in range(a.hunt_seeds)]
        curve = [(f"curve fix={fix}", seed, float(sc), float(fl), 2.0, 1.0, fix, data)
                 for fix in (1,) for fl in (2000, 1000, 400, 155) for sc in (0, 1, 5, 20) for seed in range(a.curve_seeds)]
        curve += [("curve fix=0", seed, float(sc), float(fl), 2.0, 1.0, 0, data)
                  for fl in (2000, 1000, 400, 155) for sc in (1,) for seed in range(a.curve_seeds)]
    if a.skip_curve:
        curve = []
    results = []
    with multiprocessing.Pool(a.jobs, maxtasksperchild=1) as pool:
        inc = pool.map_async(vm_incident, [(8, 0, data), (8, 1, data), (9, 0, data), (9, 1, data)])
        for res in pool.imap_unordered(vm_job, curve[: len(curve)] + hunt):
            results.append(res)
            print("CHAOS " + json.dumps(res, default=str, separators=(",", ":")), flush=True)
        for res in inc.get():
            print("CHAOS " + json.dumps(res, default=str, separators=(",", ":")), flush=True)
        # Shrink: per violation kind, the cheapest job that shows it.
        picks: dict = {}
        for res in sorted(results, key=lambda r: (r["inflow"] or 0, r["scale"] or 0, r["seed"] or 0)):
            if not res["tag"].startswith("hunt"):
                continue
            fix = int(res["tag"][-1])
            for k in res["v"]:
                if k.startswith("I3:"):
                    continue
                picks.setdefault((k, fix), res)
        work = [(res["tag"], res["seed"], res["scale"], res["inflow"], 1.0, 1.0, fix, data, k, a.budget)
                for (k, fix), res in picks.items()]
        for out in pool.imap_unordered(vm_shrink, work):
            print("SHRINK " + json.dumps(out, default=str, separators=(",", ":")), flush=True)
    print("CHAOS-DONE", flush=True)


def main(argv=None):
    ap = argparse.ArgumentParser()
    sub = ap.add_subparsers(dest="cmd", required=True)
    r = sub.add_parser("run")
    r.add_argument("--seed", type=int, default=1)
    r.add_argument("--scale", type=float, default=1.0)
    r.add_argument("--inflow", type=float, default=155)
    r.add_argument("--days", type=float, default=1.0)
    r.add_argument("--data")
    c = sub.add_parser("campaign")
    c.add_argument("--seeds", default="0-15")
    c.add_argument("--scales", default="0,1,5,20")
    c.add_argument("--inflows", default="155")
    c.add_argument("--days", type=float, default=1.0)
    c.add_argument("--jobs", type=int, default=os.cpu_count())
    c.add_argument("--data")
    c.add_argument("--out", default="-")
    s = sub.add_parser("shrink")
    s.add_argument("--seed", type=int, required=True)
    s.add_argument("--inv", required=True)
    s.add_argument("--scale", type=float, default=1.0)
    s.add_argument("--inflow", type=float, default=155)
    s.add_argument("--days", type=float, default=1.0)
    s.add_argument("--budget", type=int, default=40)
    s.add_argument("--data")
    i = sub.add_parser("incident")
    i.add_argument("--data")
    i.add_argument("--fixed", action="store_true")
    v = sub.add_parser("vm")
    v.add_argument("--data")
    v.add_argument("--jobs", type=int, default=os.cpu_count())
    v.add_argument("--hunt-seeds", type=int, default=24)
    v.add_argument("--curve-seeds", type=int, default=3)
    v.add_argument("--budget", type=int, default=30)
    v.add_argument("--skip-curve", action="store_true")
    v.add_argument("--post", action="store_true")
    wi = sub.add_parser("whatif")
    wi.add_argument("--data")
    wi.add_argument("--jobs", type=int, default=os.cpu_count())
    a = ap.parse_args(argv)
    if a.cmd == "whatif":
        return whatif(a)
    if a.cmd == "vm":
        return vm(a)
    if a.cmd == "run":
        print(json.dumps(job((a.seed, a.scale, a.inflow, a.days, a.data, {})), indent=1, default=str))
    elif a.cmd == "campaign":
        import multiprocessing
        work = [(seed, float(sc), float(fl), a.days, a.data, {})
                for fl in a.inflows.split(",") for sc in a.scales.split(",") for seed in parse_seeds(a.seeds)]
        out = sys.stdout if a.out == "-" else open(a.out, "a")
        with multiprocessing.Pool(a.jobs) as pool:
            for res in pool.imap_unordered(job, work):
                out.write("CHAOS " + json.dumps(res, default=str, separators=(",", ":")) + "\n")
                out.flush()
    elif a.cmd == "shrink":
        data = json.load(open(a.data)) if a.data else None
        p = Params(a.scale, inflow_per_day=a.inflow, days_active=a.days)
        print(json.dumps(shrink(a.seed, p, a.inv, data, a.budget), indent=1, default=str))
    elif a.cmd == "incident":
        data = json.load(open(a.data)) if a.data else None
        p = Params(1.0, inflow_per_day=155, days_active=0.75, days_quiet=0.5)
        p["env"]["DEVFLOW_TRAIN_MAX_QUEUED_ROLLUPS"] = "12"
        res = simulate(8, p, data, incident=True)
        print(json.dumps(res, indent=1, default=str))


if __name__ == "__main__":
    main()
