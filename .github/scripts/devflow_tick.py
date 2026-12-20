"""Dev-flow heartbeat: base-health breaker, escape rate and the merge digest.

The breaker (--breaker-only) runs from base-health-breaker.yml on every push
to dev; the digest runs from pr-digest.yml. The breaker also runs on
every live batch-train tick (devflow_train.py), so rollup-only traffic trips
it too. The breaker never runs in a merge_group workflow: that workflow file is the candidate's, so it gets no
write scope. The breaker (--breaker-only) runs every time; the full digest at most once an hour (the workflow gates it). It reads
the Actions and git history, decides three things and says them in one
Slack message:

- Breaker: the same job failed on merge-queue builds of >= 3 different pull
  requests inside the window, or on the newest dev push run and also on the
  run before it or on one queue pull request (one red dev run alone is a
  flake until it repeats). Groups are
  cumulative, so a failure that an entry ahead in its group explains (that
  entry failed the job, or a later build without it passed) is not counted.
  The batch train's rollups go red on their own pull request runs before
  the queue sees them, so those reds count as queue pull requests too. A
  rollup stands for its members: failures whose members overlap (one bad
  member across nested rollups, or in the queue alone) count once.
  The base is probably red: an open issue with
  the base-red label per failing job, plus a Slack line when
  SLACK_WEBHOOK_URL is set. The batch train
  pauses while any such issue is open. The breaker closes its own issue when
  the job no longer trips and a later queue build of its workflow passed.
  When a person closes one, only failures in runs created after that close
  can trip the job again.
- Escape rate: reverts and fix-forwards among the last 100 first-parent
  merges on dev, read from each pull request's title and description. Above
  2% the tight-approval mode is wanted, and it stays wanted until the rate
  is below 1.5% (APPROVAL_MODE_TIGHT is the current state). When devflow-review/v1
  reviews exist, also one rate per review engine.
- Digest: landings, queue red rate by class, queue p90, runner wait p95,
  escape rate, review quality per engine (findings fixed vs answered away
  in the author's devflow-land:v1 replies), the share of open pull requests
  that conflict, and the top flaky jobs. Retries stay at 0: a job is flaky
  when it failed and then passed on a re-run of the same commit, or failed
  on a queue group (not as a cascade) whose pull request then landed with
  the same head.

The tick never writes APPROVAL_MODE_TIGHT or any other variable: when the
escape rate wants a change it prints a warning, and a person sets the
variable. A digest can therefore never switch human review off. It never
pauses the merge queue.

The base-red issues (public on this repo) and every Slack post need the
repository variable DEVFLOW_HEARTBEAT=live. Without it a tick only prints,
and the workflows put that in the job summary.

All functions that decide are pure and take plain dicts, so the tests feed
recorded shapes. Only `Api` and `main` touch the network or git.
"""

from __future__ import annotations

import http.client
import json
import math
import os
import re
import subprocess
import sys
import time
import urllib.error
import urllib.parse
import urllib.request
from collections import defaultdict
from datetime import datetime, timedelta, timezone

# gce_route.py is a sibling (every checkout that runs this has .github/scripts),
# and -I leaves the script's directory off sys.path.
sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import gce_route  # noqa: E402

QUEUE_WORKFLOWS = ("backend-queue-ci.yml", "e2e-ci.yml")
# A merge group whose backend shards ran on the GCE runner pool has them in a
# separate "Backend GCE shards" run (backend-queue-gce.yml, workflow_dispatch),
# under the very names the hosted shards have in the queue run ("backend /
# <suite> shard <n>"). The queue run's watchdog job says which leg it chose:
# its step GCE_MARKER_STEP succeeds only for the pool (gce_route.py
# MARKER_STEP); a watchdog that chose hosted also succeeds, with that step
# skipped. The GCE run's run-name names the queue run and attempt. Only for
# the pool leg are its shard jobs folded into the queue run's jobs, so a GCE
# shard failure counts exactly like a hosted one; such a group whose GCE run
# cannot be found is warned about, never silently skipped. A shard job whose
# pool runner was lost (spot preemption, gce_route.runner_lost: GitHub failed
# it with a step unfinished and no step failed) is not folded: that says
# nothing about the base. Its hosted rerun, if any, is a queue run job and
# counts like any other.
GCE_WORKFLOW = "backend-queue-gce.yml"
GCE_WATCHDOG = "backend / GCE shards"
GCE_MARKER_STEP = "Shards run on the GCE pool"
GCE_RESULTS = "backend / GCE shard results"
GCE_TITLE = "Backend GCE shards for run {run} attempt {attempt}"
GCE_SHARD_PREFIX = "backend / "
BREAKER_WINDOW = timedelta(hours=2)
BREAKER_MIN_PRS = 3
STATS_WINDOW = timedelta(hours=24)
WAIT_WINDOW = timedelta(hours=1)
ESCAPE_WINDOW = 100
ESCAPE_THRESHOLD = 0.02  # tight mode starts above this rate
ESCAPE_EXIT = 0.015  # and ends below this one
ESCAPE_HISTORY = 400
# A filtered run listing returns at most this many results; split the window.
LISTING_CAP = 1000
MAX_PAGES = 50
# A red run is infra when every failed job failed inside a setup or install
# step, not in the test run. Job names are no signal: apt and DB failures hit
# ordinary shard jobs. Step names seen in red merge-queue builds: the backend
# test-packages, environment and database composite actions, compose pull and
# up ("Start test services"), "Prefetch vendor images", "Install ...",
# "Set up job" and the terminal inventory qualification (shards disagree).
INFRA_STEP_PATTERN = re.compile(
    r"(backend-test-packages|/environment|/database|set up|setup|install|prepare|"
    r"prefetch|start test services|compose|pull|inventory qualification|"
    r"download|checkout|cache)",
    re.IGNORECASE,
)
# Jobs whose failure is not a base signal: the required aggregates fail with
# whatever job failed (that job is counted itself), the full-run gate fails
# per pull request (a light PR without ci:full), and the breaker is this.
# The GCE routing jobs (the watchdog and the result reader) fail on GitHub
# API trouble, which says nothing about the base: a GCE shard's own failure
# counts through its folded shard job instead.
NOT_BASE_SIGNALS = frozenset({
    GCE_WATCHDOG,
    GCE_RESULTS,
    "Backend Tests Pass",
    "backend / Backend Tests Pass",  # the reusable call's aggregate inside the queue
    "E2E Tests Pass",
    "Members ran the internal suite",
    # Report-only until the overlay ceiling reaches 0; remove when it joins
    # the blocking aggregate.
    "Extended overlay cloud tests",
    "backend / Extended overlay cloud tests",
    # Report-only (drift gate step 1); remove when it joins the blocking
    # aggregate.
    "API response drift (report)",
    "backend / API response drift (report)",
    # Non-gating dev-push alarm for released migrations not yet merged back from
    # main; delta mode keeps dev merges tested until the back-merge lands.
    "Released migrations (dev push)",
    "backend / Released migrations (dev push)",
    "Base-health breaker",
})
# Two checks read every shard's records: the terminal inventory qualification
# (each shard's receipt, "unsuccessful producer") and the collection comparison
# (each shard's collection record, "found 41 records for 42 shards"). Each also
# fails whenever a shard of its run failed, and that shard is counted itself, so
# each is left out of a run where a shard failed. Otherwise it counts, a
# cancelled or timed-out shard included: that shard is not counted itself, and
# a base that only hangs shards must not go quiet. A shard's hosted rerun (a
# preempted GCE shard run again) is a shard too.
INVENTORY_JOB = "Backend terminal inventory qualification"
SHARD_CHECKS = frozenset({INVENTORY_JOB, "Every shard collected the same tests"})
SHARD_JOB = re.compile(r" shard \d+(?: \(hosted rerun\))?$")
BREAKER_LABEL = "base-red"
BREAKER_TITLE = "Base looks red: "
VARIABLE_NAME = "APPROVAL_MODE_TIGHT"
# The suffix is the group's base: dev's tip, or the head of the entry ahead.
QUEUE_BRANCH = re.compile(r"^gh-readonly-queue/[^/]+/pr-(\d+)-([0-9a-f]{40})?")
# Dev push runs of the queue's suites, and the prefix that names their jobs
# the way the queue does (the queue calls backend-ci.yml as "backend").
DEV_PUSH_WORKFLOWS = {"backend-ci.yml": "backend / ", "e2e-ci.yml": ""}
# Pages of dev push runs read to find the two newest finished ones: a burst of
# cancelled runs (a push cancels the run before it) can fill the first page.
DEV_PUSH_PAGES = 5
# The batch train's rollup pull requests (devflow_train.py). Only the train
# App's own count: author, branch and manifest, never the label alone.
TRAIN_ROLLUP_LABEL = "devflow:rollup"
TRAIN_BRANCH = "chore/devflow-train-"
TRAIN_MARKER = "<!-- devflow-train:v1 -->"
TRAIN_LOGIN = "futureagi-devflow-train[bot]"
FIX_REF = re.compile(
    r"\b(?:fix(?:es|ed)?|follow[- ]?ups?(?:\s+(?:to|of|for))?|revert(?:s|ed)?)\s+"
    r"(?:pr\s*)?#(\d+)",
    re.IGNORECASE,
)
# Merge-method landings: the subject names the pull request, the body's first
# line is its title. Squash landings: the subject is the title plus "(#N)".
MERGE_SUBJECT = re.compile(r"^Merge pull request #(\d+) ")
SQUASH_PR = re.compile(r"\(#(\d+)\)\s*$")
# GitHub's revert button ('Revert "..."') and a conventional revert: title.
REVERT_TITLE = re.compile(r'^(?:Revert "|revert(?:\([^)]*\))?!?:)', re.IGNORECASE)
FIX_TITLE = re.compile(r"^fix(?:\([^)]*\))?!?:", re.IGNORECASE)
PR_REF = re.compile(r"#(\d+)\b")
REVIEW_MARKER = "<!-- devflow-review:v1 -->"
JSON_BLOCK = re.compile(r"```json\s*\n(.*?)\n\s*```", re.DOTALL)
WRITE = {"admin", "maintain", "write"}
# The author's replies to an agent review (the land skill writes them).
REPLY_MARKER = re.compile(r"<!--\s*devflow-land:v1\s+round=\d+\s+review=(\d+)\s*-->")
REPLY_LINE = re.compile(r"^\s*-\s*([A-Z]+\d+)\s*:\s*(fixed in [0-9a-f]{7,40}|answer:.*)$", re.MULTILINE)
FLAKY_TOP = 5
# Workflows whose re-runs of the same commit show flaky jobs.
RERUN_WORKFLOWS = ("backend-ci.yml", "e2e-ci.yml", "backend-queue-ci.yml")


def parse_ts(value: str) -> datetime:
    return datetime.fromisoformat(value.replace("Z", "+00:00"))


def iso(at: datetime) -> str:
    return at.strftime("%Y-%m-%dT%H:%M:%SZ")


def percentile(values: list[float], pct: float) -> float | None:
    if not values:
        return None
    ordered = sorted(values)
    return ordered[max(0, math.ceil(pct / 100 * len(ordered)) - 1)]


def pr_number(run: dict) -> int | None:
    match = QUEUE_BRANCH.match(run.get("head_branch") or "")
    return int(match.group(1)) if match else None


def failed_steps(job: dict) -> list[str]:
    return [st["name"] for st in job.get("steps") or [] if st.get("conclusion") == "failure"]


def is_infra_job(job: dict) -> bool:
    """True when the job failed in a setup or install step. No step data means other."""
    steps = failed_steps(job)
    return bool(steps) and all(INFRA_STEP_PATTERN.search(n) for n in steps)


def wants_jobs(run: dict, now: datetime, breaker_only: bool) -> bool:
    """Whose jobs to read. A failed run, or one still going (its own failed jobs
    already count: the queue's breaker job runs inside a run that is not done).
    The digest also reads the last hour's runs for the runner wait."""
    if run.get("conclusion") == "failure" or run.get("status") != "completed":
        return True
    return not breaker_only and now - parse_ts(run["created_at"]) <= WAIT_WINDOW


def queue_failures(
    runs: list[dict], jobs_by_run: dict[int, list[dict]], prefix: str = "", dev: bool = False, prior: bool = False
) -> list[dict]:
    """{job, pr, at, started, workflow, run} per completed failed job, whether
    or not its run is done. `started` is the run's creation: what it tested
    was fixed then. `prefix` names a dev push run's jobs as the queue names them;
    `dev` marks the failures of a dev push run, and `prior` those of the run
    before the newest one."""
    out = []
    for r in runs:
        jobs = jobs_by_run.get(r["id"], [])
        shard_failed = any(j.get("conclusion") == "failure" and SHARD_JOB.search(j["name"]) for j in jobs)
        for j in jobs:
            if (
                j.get("status", "completed") == "completed"
                and j.get("conclusion") == "failure"
                and j["name"] not in NOT_BASE_SIGNALS
                and not (shard_failed and j["name"].removeprefix(GCE_SHARD_PREFIX) in SHARD_CHECKS)
            ):
                out.append({
                    "job": prefix + j["name"], "pr": None if dev else pr_number(r), "workflow": r.get("path"),
                    "at": j.get("completed_at") or r["updated_at"], "started": r.get("created_at"), "run": r["id"],
                    **({"dev": True} if dev else {}), **({"prior": True} if prior else {}),
                })
    return out


def queue_base(run: dict) -> str | None:
    match = QUEUE_BRANCH.match(run.get("head_branch") or "")
    return match.group(2) if match else None


def ahead(run: dict, by_head: dict) -> list[dict]:
    """The same workflow's runs of the entries ahead of this group, nearest first.
    A group is built on the head of the entry ahead, so the chain follows bases."""
    out, base = [], queue_base(run)
    while (run.get("path"), base) in by_head and len(out) < len(by_head):
        prev = by_head[(run.get("path"), base)]
        out.append(prev)
        base = queue_base(prev)
    return out


def job_passed(run: dict, job: str, jobs_by_run: dict[int, list[dict]]) -> bool:
    return run.get("conclusion") == "success" or any(
        j["name"] == job and j.get("conclusion") == "success" for j in jobs_by_run.get(run["id"], [])
    )


def out_of_queue(events: list[tuple[datetime, str]], start: datetime, end: datetime, ignore: tuple = ()) -> bool:
    """True when the pull request was out of the merge queue at some moment in
    [start, end): it left by a removal whose reason is not in `ignore`, or had
    left before `start` and was not added again. `events` is queue_events()'s,
    oldest first. No events (none, or not read) is never out."""
    last = None
    for at, kind in events:
        if at >= end:
            break
        if at <= start:
            last = kind
        elif kind != "added" and kind not in ignore:
            return True
    return last is not None and last != "added" and last not in ignore


def independent(
    failures: list[dict], runs: list[dict], jobs_by_run: dict[int, list[dict]],
    events: dict[int, list[tuple[datetime, str]]] | None = None,
) -> list[dict]:
    """The failures a defect ahead in the same group does not explain.

    Queue groups are cumulative, so one bad entry at the front fails every
    group behind it. A failure on PR X's group is dropped when:
    - an entry ahead in that group failed a job in the same workflow, or its
      run was cancelled (GitHub evicts it for its failed checks), or it left
      the queue without merging
      once the group was built (`events`, see queue_events: a dequeue, a
      closed rollup or failed checks); a group built on it holds its content;
    - X's group stopped being tested before the job finished: GitHub started
      a later build of X's group, or X left the queue for a reason other than
      its own failed checks. Such a run still concludes failure;
    - a later build of X's group without one of the entries ahead passed the job.
    Dev push failures are the base itself and always stay.
    """
    events = events or {}
    far = datetime.max.replace(tzinfo=timezone.utc)
    by_id = {r["id"]: r for r in runs}
    by_head = {(r.get("path"), r.get("head_sha")): r for r in runs if r.get("head_sha")}
    failed = {f["run"] for f in failures if "run" in f} | {r["id"] for r in runs if r.get("conclusion") == "cancelled"}
    out = []
    for f in failures:
        run = by_id.get(f.get("run"))
        if f.get("dev") or run is None:
            out.append(f)
            continue
        start, done = parse_ts(run["created_at"]), parse_ts(f["at"])
        front = ahead(run, by_head)
        if any(r["id"] in failed or out_of_queue(events.get(pr_number(r), []), start, far) for r in front):
            continue
        if out_of_queue(events.get(f["pr"], []), start, done, ignore=("failed_checks",)) or any(
            pr_number(r) == f["pr"] and r.get("path") == run.get("path") and start < parse_ts(r["created_at"]) < done
            for r in runs
        ):
            continue
        prs = {pr_number(r) for r in front}
        rebuilt = [
            r for r in runs
            if pr_number(r) == f["pr"] and r.get("path") == run.get("path")
            and r["created_at"] > run["created_at"]
            and prs - {pr_number(a) for a in ahead(r, by_head)}
        ]
        if prs and any(job_passed(r, f["job"], jobs_by_run) for r in rebuilt):
            continue
        out.append(f)
    return out


def detect_breaker(failures: list[dict], now: datetime) -> list[dict]:
    """failures: {job, pr, at} per failed job on a merge-queue run, and
    {job, dev: True, at} per failed job on the newest dev push run (with
    prior: True, on the dev push run before it).

    Returns one entry per job name, worst first, that failed inside the window
    for >= BREAKER_MIN_PRS different pull requests, or on the newest dev push
    run and also on the run before it ("dev": 2) or on one queue pull request
    ("dev": 1). One red dev run alone is a flake until it repeats. The run
    before the newest counts at any age. Give it independent() failures.
    A failure with `members` (a rollup's) counts only where its members
    overlap no other counted failure's (see disjoint_prs).
    """
    groups: dict[str, list[tuple[int, frozenset]]] = defaultdict(list)
    dev_jobs, prior_jobs = set(), set()
    for f in failures:
        if f.get("prior"):
            prior_jobs.add(f["job"])
        elif now - parse_ts(f["at"]) > BREAKER_WINDOW:
            continue
        elif f.get("dev"):
            dev_jobs.add(f["job"])
        elif f["pr"] is not None:
            groups[f["job"]].append((f["pr"], frozenset(f.get("members") or (f["pr"],))))
    tripped = []
    for job in set(groups) | dev_jobs:
        dev = 2 if job in prior_jobs else 1
        prs = disjoint_prs(groups[job])
        if job in dev_jobs and (dev == 2 or prs):
            tripped.append({"job": job, "prs": prs, "dev": dev})
        elif len(prs) >= BREAKER_MIN_PRS:
            tripped.append({"job": job, "prs": prs})
    return sorted(tripped, key=lambda t: (-len(t["prs"]), t["job"]))


def disjoint_prs(groups: list[tuple[int, frozenset]]) -> list[int]:
    """The pull requests of failures whose member sets share no pull request,
    smallest first: rollups split around one bad member count once, and so
    does a member that also failed alone."""
    seen: set[int] = set()
    out: set[int] = set()
    for pr, members in sorted(groups, key=lambda g: (len(g[1]), g[0])):
        if pr not in out and not members & seen:
            seen |= members
            out.add(pr)
    return sorted(out)


def bot(login: str | None) -> str:
    """REST says 'name[bot]', GraphQL and variables may say 'name'."""
    return (login or "").lower().removesuffix("[bot]")


def rollup_members(issues: list[dict], login: str) -> dict[str, dict]:
    """{built head sha: {pr, branch, members}} of the train App's rollup pull
    requests, from the manifest in each body."""
    out = {}
    for issue in issues:
        body = issue.get("body") or ""
        if "pull_request" not in issue or bot((issue.get("user") or {}).get("login")) != bot(login):
            continue
        match = JSON_BLOCK.search(body.split(TRAIN_MARKER, 1)[1]) if TRAIN_MARKER in body else None
        try:
            manifest = json.loads(match.group(1)) if match else {}
            members = sorted({int(m["pr"]) for m in manifest.get("members") or []})
        except (ValueError, TypeError, KeyError, AttributeError):
            continue
        if manifest.get("head_sha") and members:
            out[manifest["head_sha"]] = {
                "pr": issue["number"], "branch": TRAIN_BRANCH + str(manifest.get("id")), "members": members,
            }
    return out


def matching_rollup(run: dict, rollups: dict[str, dict], repo: str) -> dict | None:
    rollup = rollups.get(run.get("head_sha"))
    if not rollup:
        return None
    if any(pr.get("number") == rollup["pr"] for pr in run.get("pull_requests") or []):
        return rollup
    head = (run.get("head_repository") or {}).get("full_name")
    # Without a PR association the branch identifies the rollup only within
    # the base repository's namespace.
    if (
        head
        and head.lower() == repo.lower()
        and run.get("head_branch") == rollup["branch"]
    ):
        return rollup
    return None


def rollup_failures(
    runs: list[dict],
    jobs_by_run: dict[int, list[dict]],
    rollups: dict[str, dict],
    repo: str,
) -> list[dict]:
    """queue_failures() of the rollups' own pull request runs, named as the
    queue names its jobs, each with its rollup's number and members."""
    out = []
    for r in runs:
        rollup = matching_rollup(r, rollups, repo)
        if not rollup:
            continue
        prefix = DEV_PUSH_WORKFLOWS.get(os.path.basename(r.get("path") or ""), "")
        for f in queue_failures([r], jobs_by_run, prefix):
            out.append({**f, "pr": rollup["pr"], "members": rollup["members"]})
    return out


def resolved_trips(issues: list[dict], tripped: list[dict], failures: list[dict], runs: list[dict]) -> list[dict]:
    """Open base-red issues the breaker may close: the job no longer trips, and a
    queue build of the job's workflow (any queue workflow when unknown) passed
    after both the issue and the job's last failure. An idle queue closes nothing."""
    now_red = {t["job"] for t in tripped}
    out = []
    for issue in issues:
        job = issue["title"][len(BREAKER_TITLE):]
        if not issue["title"].startswith(BREAKER_TITLE) or job in now_red:
            continue
        mine = [f for f in failures if f["job"] == job]
        last_bad = max([parse_ts(issue["created_at"])] + [parse_ts(f["at"]) for f in mine])
        workflows = {f["workflow"] for f in mine if f.get("workflow")}
        green = [
            r for r in runs
            if r.get("conclusion") == "success"
            and (not workflows or r.get("path") in workflows)
            and parse_ts(r.get("updated_at") or r["created_at"]) > last_bad
            and parse_ts(r["created_at"]) > last_bad
        ]
        if green:
            out.append({"number": issue["number"], "job": job, "run": max(green, key=lambda r: r["created_at"])["id"]})
    return out


def manual_closes(issues: list[dict]) -> dict[str, datetime]:
    """{job: newest close} of the closed base-red issues a person closed. The
    breaker's own closes (by the bot that filed the issue) do not count."""
    out: dict[str, datetime] = {}
    for issue in issues:
        closer, author = issue.get("closed_by") or {}, issue.get("user") or {}
        if not issue["title"].startswith(BREAKER_TITLE) or not issue.get("closed_at"):
            continue
        if closer.get("type") == "Bot" and closer.get("login") == author.get("login"):
            continue
        job, at = issue["title"][len(BREAKER_TITLE):], parse_ts(issue["closed_at"])
        out[job] = max(at, out.get(job, at))
    return out


def after_manual_close(failures: list[dict], closes: dict[str, datetime]) -> list[dict]:
    """The failures whose run started after the newest manual close of their
    job's issue: the person who closed it said the base was fixed then."""
    return [
        f for f in failures
        if f["job"] not in closes or parse_ts(f.get("started") or f["at"]) > closes[f["job"]]
    ]


def landing(c: dict) -> dict:
    """{own, title, text} of one first-parent commit on dev."""
    merge = MERGE_SUBJECT.match(c["subject"])
    body = c.get("body") or ""
    if merge:
        title = next((line.strip() for line in body.splitlines() if line.strip()), "")
        return {"own": int(merge.group(1)), "title": title, "text": body}
    squash = SQUASH_PR.search(c["subject"])
    return {
        "own": int(squash.group(1)) if squash else None,
        "title": c["subject"],
        "text": f"{c['subject']}\n{body}",
    }


def reviewer(r: dict) -> str:
    return ((r.get("author") or {}).get("login") or "").lower()


def trusted(r: dict, writers: set[str]) -> bool:
    """A devflow-review/v1 review by someone with write access. Not the
    authorAssociation: GitHub shows an org member with private membership as
    CONTRIBUTOR to GITHUB_TOKEN."""
    return REVIEW_MARKER in (r.get("body") or "") and reviewer(r) in writers


def review_engine(reviews: list[dict], writers: set[str]) -> str | None:
    """Engine of the newest trusted devflow-review/v1 review; "unknown" when it
    names none; None when the pull request has no such review."""
    trusted_reviews = sorted((r for r in reviews if trusted(r, writers)), key=lambda r: r.get("submittedAt") or "")
    for r in reversed(trusted_reviews):
        verdict = review_verdict(r["body"])
        if verdict:
            engine = verdict.get("engine")
            return engine if isinstance(engine, str) and engine else "unknown"
    return None


def review_verdict(body: str) -> dict | None:
    """The devflow-review/v1 verdict of a review body, or None. Exactly one
    ```json fence, after the marker (parsing v2.1): a finding's text could
    carry a fenced fake verdict, so any other count is no verdict."""
    if body.count("```json") != 1:
        return None
    match = JSON_BLOCK.search(body)
    if not match or match.start() < body.find(REVIEW_MARKER):
        return None
    try:
        verdict = json.loads(match.group(1))
    except ValueError:
        return None
    return verdict if isinstance(verdict, dict) and verdict.get("schema") == "devflow-review/v1" else None


def tight_wanted(rate: float, tight_now: bool) -> bool:
    """Hysteresis: enter tight mode above 2%, leave it below 1.5%."""
    return rate >= ESCAPE_EXIT if tight_now else rate > ESCAPE_THRESHOLD


def escape_rate(commits: list[dict], details: dict[int, dict] | None = None, tight_now: bool = False) -> dict:
    """commits: newest-first first-parent {sha, subject, body} on dev.

    details: {pr: {"body", "engine"}} read from the API (the description a
    merge commit does not carry, and the review engine); may be partial.
    The window is the newest ESCAPE_WINDOW commits. Older commits only tell
    which #N are pull requests, so "fixes #N" on an issue is not counted.
    A revert is an escape by its title. A fix-forward has a fix: title and
    references an earlier landing: "fixes/follow-up to/reverts #N" in the
    title or description, or any "#N" in the title. The escaped pull
    request is #N. `tight_now` is APPROVAL_MODE_TIGHT today (see tight_wanted).
    """
    details = details or {}
    lands = [landing(c) for c in commits]
    known = {land["own"] for land in lands if land["own"]}
    window = list(zip(commits[:ESCAPE_WINDOW], lands[:ESCAPE_WINDOW]))
    escapes = []
    for c, land in window:
        own = land["own"]
        text = f"{land['text']}\n{(details.get(own) or {}).get('body') or ''}"
        revert = bool(REVERT_TITLE.match(land["title"]))
        refs = set()
        # Only a fix or a revert can be a fix-forward: a ci: or chore: title
        # that says "follow-up to #N" is planned work (13 of 100 on dev read
        # that way before this rule, 4 with it).
        if revert or FIX_TITLE.match(land["title"]):
            refs = {int(n) for n in FIX_REF.findall(text)}
            refs |= {int(n) for n in PR_REF.findall(land["title"])}
        refs = {n for n in refs if n in known and n != own and (own is None or n < own)}
        if revert or refs:
            escapes.append({
                "sha": c["sha"][:10], "pr": own, "subject": land["title"],
                "kind": "revert" if revert else "fix-forward", "refs": sorted(refs),
            })
    total = len(window)
    rate = len(escapes) / total if total else 0.0
    return {
        "count": len(escapes), "total": total, "rate": rate, "tight": tight_wanted(rate, tight_now),
        "escapes": escapes, "by_engine": by_engine([land["own"] for _, land in window], escapes, details),
    }


def by_engine(window_prs: list, escapes: list[dict], details: dict[int, dict]) -> dict:
    """{engine: {"count", "total", "rate"}} over the window's reviewed pull requests.

    An escape counts against the engine that reviewed the escaped pull
    request (#N it references), not the one that reviewed the fix. Empty
    when no pull request in the window has a devflow review.
    """
    engine = {n: (details.get(n) or {}).get("engine") for n in set(window_prs) | {r for e in escapes for r in e["refs"]}}
    totals: dict[str, int] = defaultdict(int)
    for n in window_prs:
        if engine.get(n):
            totals[engine[n]] += 1
    if not totals:
        return {}
    counts: dict[str, int] = defaultdict(int)
    for e in escapes:
        for name in {engine.get(r) for r in e["refs"]} - {None}:
            counts[name] += 1
    return {
        name: {"count": counts[name], "total": totals[name], "rate": counts[name] / totals[name]}
        for name in sorted(totals)
    }


def rerun_flakes(runs: list[dict], jobs_all: dict[int, list[dict]]) -> list[dict]:
    """{job, workflow, url} per job that failed on one attempt of a run and
    passed on a later attempt of the same run (the same commit).
    jobs_all: jobs?filter=all of runs with run_attempt > 1."""
    out = []
    for r in runs:
        jobs = jobs_all.get(r["id"]) or []
        for name in {j["name"] for j in jobs}:
            mine = [j for j in jobs if j["name"] == name]
            failed = [j for j in mine if j.get("conclusion") == "failure"]
            first = min((j.get("run_attempt") or 1 for j in failed), default=None)
            if first is not None and any(
                j.get("conclusion") == "success" and (j.get("run_attempt") or 1) > first for j in mine
            ):
                url = min(failed, key=lambda j: j.get("run_attempt") or 1).get("html_url") or r.get("html_url")
                out.append({"job": name, "workflow": r.get("path"), "url": url})
    return out


def queue_flakes(failures: list[dict], runs: list[dict], group_heads: dict[int, str], landed: dict[int, str]) -> list[dict]:
    """{job, workflow, url} per independent() queue failure whose pull request
    later landed with the head that group tested.
    group_heads: {run id: the PR head in that group}; landed: {PR: landed head}."""
    by_id = {r["id"]: r for r in runs}
    return [
        {"job": f["job"], "workflow": f.get("workflow"), "url": (by_id.get(f["run"]) or {}).get("html_url")}
        for f in failures
        if not f.get("dev") and f.get("pr") in landed and group_heads.get(f.get("run")) == landed[f["pr"]]
    ]


def top_flaky(flakes: list[dict], n: int = 5) -> list[dict]:
    """[{job, workflow, count, url}] most frequent first, one link each."""
    counts: dict[tuple, list] = defaultdict(list)
    for f in flakes:
        counts[(f.get("workflow") or "", f["job"])].append(f.get("url"))
    ranked = sorted(counts.items(), key=lambda kv: (-len(kv[1]), kv[0]))
    return [
        {"workflow": wf, "job": job, "count": len(urls), "url": next((u for u in urls if u), None)}
        for (wf, job), urls in ranked[:n]
    ]


def review_quality(reviews: list[dict], comments: list[dict], author: str, writers: set[str]) -> dict:
    """{engine: {"findings", "fixed", "answered"}} on one pull request.

    Findings come from trusted devflow-review/v1 reviews; the author's
    devflow-land:v1 replies (review=<id>) answer each one "fixed in <sha>" or
    "answer: <reason>". A finding without a reply counts in neither."""
    replies: dict[str, dict[str, str]] = defaultdict(dict)
    for c in comments:
        header = REPLY_MARKER.search(c.get("body") or "")
        if header and ((c.get("author") or {}).get("login") or "").lower() == author.lower():
            for fid, answer in REPLY_LINE.findall(c["body"]):
                replies[header.group(1)][fid] = "fixed" if answer.startswith("fixed") else "answered"
    out: dict[str, dict[str, int]] = {}
    for r in reviews:
        if not trusted(r, writers):
            continue
        verdict = review_verdict(r["body"])
        if not verdict:
            continue
        engine = verdict.get("engine") if isinstance(verdict.get("engine"), str) and verdict.get("engine") else "unknown"
        tally = out.setdefault(engine, {"findings": 0, "fixed": 0, "answered": 0})
        answers = replies.get(str(r.get("databaseId")), {})
        for finding in verdict.get("findings") or []:
            fid = finding.get("id") if isinstance(finding, dict) else None
            tally["findings"] += 1
            if fid in answers:
                tally[answers[fid]] += 1
    return out


def quality_by_engine(details: dict[int, dict], window_prs: list) -> dict:
    """review_quality() summed per engine over the window's pull requests."""
    total: dict[str, dict[str, int]] = {}
    for n in set(window_prs):
        for engine, tally in ((details.get(n) or {}).get("quality") or {}).items():
            agg = total.setdefault(engine, {"findings": 0, "fixed": 0, "answered": 0})
            for key, value in tally.items():
                agg[key] += value
    return dict(sorted(total.items()))


def queue_stats(runs: list[dict], jobs_by_run: dict[int, list[dict]], now: datetime, hours: int = 24) -> dict:
    """Red rate by class and queue p90 over completed merge_group runs in the
    window; runner wait p95 over the last hour's runs."""
    since = now - timedelta(hours=hours)
    done = [r for r in runs if r.get("conclusion") in ("success", "failure") and parse_ts(r["created_at"]) >= since]
    red = {"infra": 0, "other": 0}
    for r in done:
        if r["conclusion"] != "failure":
            continue
        failed = [j for j in jobs_by_run.get(r["id"], []) if j.get("conclusion") == "failure"]
        red["infra" if failed and all(is_infra_job(j) for j in failed) else "other"] += 1
    waits = [(parse_ts(r["updated_at"]) - parse_ts(r["created_at"])).total_seconds() for r in done]
    recent = {r["id"] for r in runs if now - parse_ts(r["created_at"]) <= WAIT_WINDOW}
    runner_waits = [
        (parse_ts(j["started_at"]) - parse_ts(j["created_at"])).total_seconds()
        for run_id, js in jobs_by_run.items()
        if run_id in recent
        for j in js
        if j.get("started_at") and j.get("created_at")
    ]
    return {
        "runs": len(done),
        "red": red,
        "red_rate": (red["infra"] + red["other"]) / len(done) if done else 0.0,
        "queue_p90_s": percentile(waits, 90),
        "runner_p95_s": percentile(runner_waits, 95),
    }


def dirty_share(mergeables: list[str]) -> float | None:
    return mergeables.count("CONFLICTING") / len(mergeables) if mergeables else None


def fmt_dur(seconds: float | None) -> str:
    if seconds is None:
        return "n/a"
    return f"{seconds / 60:.1f}m" if seconds >= 90 else f"{seconds:.0f}s"


def pct(x: float | None) -> str:
    return "n/a" if x is None else f"{x * 100:.1f}%"


def render_digest(
    landings: int, stats: dict, esc: dict, dirty: float | None, breaker: list[dict],
    flaky: list[dict] = (), quality: dict | None = None,
) -> str:
    lines = ["*dev flow, last hour*"]
    for b in breaker:
        lines.append(breaker_line(b))
    lines.append(f"- landings in the last hour: {landings}")
    lines.append(
        f"- queue red rate (24h, {stats['runs']} runs): {pct(stats['red_rate'])} "
        f"(infra {stats['red']['infra']}, other {stats['red']['other']})"
    )
    lines.append(f"- queue run time p90: {fmt_dur(stats['queue_p90_s'])}")
    lines.append(f"- runner job wait p95 (1h): {fmt_dur(stats['runner_p95_s'])}")
    flag = " :warning: tight approval wanted (on above 2%, off below 1.5%)" if esc["tight"] else ""
    lines.append(f"- escape rate (last {esc['total']} merges): {pct(esc['rate'])} ({esc['count']}){flag}")
    for name, e in (esc.get("by_engine") or {}).items():
        lines.append(f"  - reviewed by `{name}`: {pct(e['rate'])} ({e['count']} of {e['total']})")
    if quality:
        lines.append(f"- review quality (last {esc['total']} merges): findings fixed vs answered away")
        for name, q in quality.items():
            replied = q["fixed"] + q["answered"]
            share = q["fixed"] / replied if replied else None
            lines.append(
                f"  - `{name}`: {pct(share)} fixed ({q['fixed']} fixed, {q['answered']} answered, "
                f"{q['findings'] - replied} without a reply, of {q['findings']})"
            )
    lines.append(f"- open PRs in conflict (DIRTY): {pct(dirty)}")
    if flaky:
        lines.append("- flaky jobs (24h: failed, then passed on the same commit):")
        for f in flaky:
            link = f" <{f['url']}|run>" if f.get("url") else ""
            lines.append(f"  - `{f['job']}` ({f['workflow'].rsplit('/', 1)[-1]}) x{f['count']}{link}")
    return "\n".join(lines)


class Api:
    def __init__(self, repo: str, token: str):
        self.repo = repo
        self.headers = {
            "Accept": "application/vnd.github+json",
            "Authorization": f"Bearer {token}",
            "X-GitHub-Api-Version": "2022-11-28",
            "User-Agent": "devflow-tick",
        }
        self.permissions: dict[str, bool] = {}  # login -> has write, for one tick
        self.request_count = 0
        # Immutable completed-run job/GCE caches across loop ticks; pruned by window.
        self.completed_jobs: dict[tuple, tuple[datetime, list[dict]]] = {}
        self.completed_gce_shards: dict[tuple, tuple[datetime, list[dict]]] = {}

    def request(self, method: str, url: str, body: dict | None = None):
        """(json, Link header)."""
        headers = dict(self.headers)
        data = json.dumps(body).encode() if body is not None else None
        if not url.startswith("https://"):
            url = f"https://api.github.com{url}"
        if not url.startswith("https://api.github.com/"):
            raise ValueError(f"refusing to send the token to {url.split('?')[0]}")
        req = urllib.request.Request(url, data=data, method=method, headers=headers)
        for attempt in range(3):
            try:
                self.request_count += 1
                with urllib.request.urlopen(req, timeout=60) as res:
                    raw = res.read()
                    return (json.loads(raw) if raw else None), res.headers.get("Link", "")
            except (TimeoutError, urllib.error.URLError, http.client.IncompleteRead) as err:
                # Reads only: a write is never retried, so it is never doubled.
                transient = not isinstance(err, urllib.error.HTTPError) or err.code in (502, 503, 504)
                if method != "GET" or not transient or attempt == 2:
                    raise
                time.sleep(2 ** attempt)
        raise AssertionError("unreachable")

    def call(self, method: str, path: str, body: dict | None = None):
        return self.request(method, path, body)[0]

    def get(self, path: str):
        return self.call("GET", f"/repos/{self.repo}{path}")

    def get_all(self, path: str, key: str | None = None) -> list:
        """Every page of a list endpoint, following Link rel="next"."""
        items = []
        url = path if path.startswith("https://") else f"/repos/{self.repo}{path}"
        for _ in range(MAX_PAGES):
            page, link = self.request("GET", url)
            items.extend(page[key] if key else page)
            match = re.search(r'<([^>]+)>;\s*rel="next"', link or "")
            if not match:
                return items
            url = match.group(1)
        raise RuntimeError(f"more than {MAX_PAGES} pages at {path}")

    def graphql(self, query: str):
        return self.call("POST", "/graphql", {"query": query})

    def writers(self, logins: set[str]) -> set[str]:
        """The logins with admin, maintain or write on the repo, each read once per tick."""
        cache = self.permissions
        for login in sorted(logins - set(cache) - {""}):
            try:
                data = self.get(f"/collaborators/{urllib.parse.quote(login)}/permission") or {}
            except urllib.error.HTTPError as err:
                if err.code != 404:
                    raise
                data = {}
            cache[login] = data.get("role_name") in WRITE or data.get("permission") in WRITE
        return {login for login in logins if cache.get(login)}


def list_runs(api: Api, workflow: str, since: datetime, until: datetime, event: str = "merge_group") -> list[dict]:
    """Every run of a workflow created in [since, until], of one event ("" is
    every event). A filtered listing stops at LISTING_CAP results, so a fuller
    window is split in two."""
    created = urllib.parse.quote(f"{iso(since)}..{iso(until)}")
    # Every event's runs make large pages, which GitHub answered with 502s
    # (26 Nov, read-only run): smaller pages for that listing.
    size = 100 if event else 30
    path = f"/actions/workflows/{workflow}/runs?{f'event={event}&' if event else ''}per_page={size}&created={created}"
    first, link = api.request("GET", f"/repos/{api.repo}{path}")
    if first.get("total_count", 0) >= LISTING_CAP and until - since > timedelta(minutes=2):
        mid = since + (until - since) / 2
        return list_runs(api, workflow, since, mid, event) + list_runs(api, workflow, mid + timedelta(seconds=1), until, event)
    items = list(first.get("workflow_runs") or [])
    match = re.search(r'<([^>]+)>;\s*rel="next"', link or "")
    if not match:
        return items
    return items + api.get_all(match.group(1), "workflow_runs")


def collect_flaky(api: Api, now: datetime, runs: list[dict], failures: list[dict], jobs_by_run, commits: list[dict]) -> list[dict]:
    """top_flaky() over the stats window: re-runs of the same commit, and queue
    failures (cascades removed) whose pull request landed with the tested head."""
    reruns = [
        r for wf in RERUN_WORKFLOWS for r in list_runs(api, wf, now - STATS_WINDOW, now, event="")
        if (r.get("run_attempt") or 1) > 1
    ]
    jobs_all = {r["id"]: api.get_all(f"/actions/runs/{r['id']}/jobs?filter=all&per_page=100", "jobs") for r in reruns}
    # A merge landing's second parent is the head that landed.
    landed = {land["own"]: c["parents"][1] for c in commits if len(c.get("parents") or []) == 2
              for land in [landing(c)] if land["own"]}
    mine = [f for f in independent(failures, runs, jobs_by_run) if f.get("pr") in landed]
    by_id = {r["id"]: r for r in runs}
    group_heads = {}
    for run_id in {f["run"] for f in mine}:
        try:
            parents = (api.get(f"/commits/{by_id[run_id]['head_sha']}") or {}).get("parents") or []
        except urllib.error.HTTPError as err:
            # A group commit nothing refers to any more can be gone: not counted.
            print(f"flaky: group commit of run {run_id} unreadable ({err.code})")
            continue
        if len(parents) == 2:
            group_heads[run_id] = parents[1]["sha"]
    return top_flaky(rerun_flakes(reruns, jobs_all) + queue_flakes(mine, runs, group_heads, landed), FLAKY_TOP)


def routed_to_gce(jobs: list[dict]) -> bool:
    """The queue run's GCE watchdog chose the pool leg (gce_route.py
    watchdog_leg, the same rule): exactly one watchdog job, concluded
    success, with exactly one GCE_MARKER_STEP that succeeded. A watchdog that
    chose hosted also succeeds, with that step skipped: its group's shards ran
    hosted, in the queue run itself, and nothing is folded or warned about."""
    found = [j for j in jobs if j.get("name") == GCE_WATCHDOG]
    if len(found) != 1 or found[0].get("conclusion") != "success":
        return False
    steps = found[0].get("steps")
    markers = [s for s in steps if isinstance(s, dict) and s.get("name") == GCE_MARKER_STEP] if isinstance(
        steps, list) else []
    return len(markers) == 1 and markers[0].get("conclusion") == "success"


def _run_cache_key(run: dict) -> tuple | None:
    """Cache key for an immutable completed workflow run; None while running."""
    if run.get("status") != "completed" or run.get("id") is None:
        return None
    return (run["id"], run.get("run_attempt") or 1, run.get("updated_at") or "")


def _run_timestamp(run: dict, fallback: datetime | None) -> datetime | None:
    created = run.get("created_at")
    if created:
        try:
            return parse_ts(created)
        except ValueError:
            pass
    return fallback


def prune_run_caches(api: Api, cutoff: datetime) -> None:
    """Drop completed-run job and GCE cache entries older than `cutoff`."""
    for attr in ("completed_jobs", "completed_gce_shards"):
        cache = getattr(api, attr, None)
        if isinstance(cache, dict):
            for key in [k for k, (ts, _) in cache.items() if ts < cutoff]:
                del cache[key]


def run_jobs(api: Api, run: dict, now: datetime | None = None) -> list[dict]:
    """A run's latest-attempt jobs, cached on `api` once the run completed."""
    key = _run_cache_key(run)
    cache = getattr(api, "completed_jobs", None)
    if key is not None and isinstance(cache, dict) and key in cache:
        return list(cache[key][1])
    jobs = api.get_all(f"/actions/runs/{run['id']}/jobs?filter=latest&per_page=100", "jobs")
    ts = _run_timestamp(run, now) if key is not None else None
    if key is not None and isinstance(cache, dict) and ts is not None:
        cache[key] = (ts, list(jobs))
    return list(jobs)


def gce_shard_jobs(api: Api, run: dict, now: datetime | None = None) -> list[dict] | None:
    """The shard jobs of the GCE shard run for this queue run's attempt, or
    None when there is not exactly one such run (the caller warns). A shard
    job whose pool runner was lost (gce_route.runner_lost) is left out: spot
    preemption is not a base failure.

    REST cost (gcp-runners README, "API budget", ops-side reads): one run
    listing and one jobs listing (one page: a GCE run has fewer than 100
    jobs), so 2 calls per routed queue run whose jobs this tick reads, each
    read tried at most 3 times (Api.request). This is periodic ops spend from
    the repository's GITHUB_TOKEN quota, outside a routed group's budget
    (gce_route.routed_group_call_budget, at most gce_route.GROUP_CALL_LIMIT)
    and not counted in it."""
    key = _run_cache_key(run)
    cache = getattr(api, "completed_gce_shards", None)
    if key is not None and isinstance(cache, dict) and key in cache:
        return list(cache[key][1])
    title = GCE_TITLE.format(run=run["id"], attempt=run.get("run_attempt") or 1)
    listing = api.get(
        f"/actions/workflows/{GCE_WORKFLOW}/runs?event=workflow_dispatch&head_sha={run['head_sha']}&per_page=100"
    ) or {}
    found = [g for g in listing.get("workflow_runs") or [] if g.get("display_title") == title]
    if len(found) != 1:
        return None
    jobs = api.get_all(f"/actions/runs/{found[0]['id']}/jobs?filter=latest&per_page=100", "jobs")
    shards = [j for j in jobs if (j.get("name") or "").startswith(GCE_SHARD_PREFIX)]
    # A preempted shard is never a failure here: it is counted on its own
    # line, as preempted (infra), and left out of the folded jobs.
    preempted = [j for j in shards if gce_route.runner_lost(j)]
    if preempted:
        print(f"queue run {run['id']}: {len(preempted)} GCE shard job(s) preempted (pool runner lost): counted as"
              " preempted (infra), not as failures")
    kept = [j for j in shards if not gce_route.runner_lost(j)]
    gce_status = found[0].get("status")
    gce_done = (
        gce_status == "completed"
        if gce_status is not None
        else bool(jobs) and all(j.get("status") == "completed" for j in jobs)
    )
    ts = _run_timestamp(run, now) if key is not None else None
    if key is not None and isinstance(cache, dict) and gce_done and ts is not None:
        cache[key] = (ts, list(kept))
    return kept


def fold_gce_jobs(
    api: Api, runs: list[dict], jobs_by_run: dict[int, list[dict]], now: datetime | None = None
) -> None:
    """Add each routed queue run's GCE shard jobs to that run's jobs, in place."""
    for r in runs:
        jobs = jobs_by_run.get(r["id"])
        if not jobs or not routed_to_gce(jobs):
            continue
        shards = gce_shard_jobs(api, r, now) if r.get("head_sha") else None
        if shards is None:
            print(f"::warning::queue run {r['id']} was routed to the GCE pool, but its GCE shard run was not"
                  " found exactly once: shard failures there (if any) are not counted")
            continue
        jobs.extend(shards)


def collect_queue(api: Api, now: datetime, breaker_only: bool):
    window = BREAKER_WINDOW if breaker_only else STATS_WINDOW
    prune_run_caches(api, now - window)
    runs, jobs_by_run = [], {}
    for wf in QUEUE_WORKFLOWS:
        runs.extend(list_runs(api, wf, now - window, now))
    runs.sort(key=lambda r: r["created_at"], reverse=True)
    for r in runs:
        if wants_jobs(r, now, breaker_only):
            jobs_by_run[r["id"]] = run_jobs(api, r, now)
    fold_gce_jobs(api, runs, jobs_by_run, now)
    return runs, queue_failures(runs, jobs_by_run), jobs_by_run


def queue_events(api: Api, prs: set[int]) -> dict[int, list[tuple[datetime, str]]]:
    """{pr: [(when, kind)], oldest first} of each pull request's merge-queue
    events: "added", or a removal's reason in lower case ("manual" for a
    dequeue or a closed rollup, "failed_checks", ...). GitHub records a merge
    as a removal with reason "merged"; that one is left out. 25 pull requests
    per GraphQL query. A failed read is logged and returns {}: independence
    then rests on the failed runs alone, as before, and no trip is hidden."""
    owner, name = api.repo.split("/")
    out: dict[int, list[tuple[datetime, str]]] = {}
    numbers = sorted(prs)
    try:
        for i in range(0, len(numbers), 25):
            fields = " ".join(
                f"p{n}: pullRequest(number: {n}) {{ number timelineItems(itemTypes: [ADDED_TO_MERGE_QUEUE_EVENT,"
                " REMOVED_FROM_MERGE_QUEUE_EVENT], last: 50) { nodes { __typename ... on AddedToMergeQueueEvent"
                " { createdAt } ... on RemovedFromMergeQueueEvent { createdAt reason } } } }"
                for n in numbers[i:i + 25]
            )
            data = api.graphql(f'{{ repository(owner: "{owner}", name: "{name}") {{ {fields} }} }}') or {}
            if data.get("errors"):
                print(f"::warning::merge-queue events partly read: {data['errors'][0].get('message')}")
            for node in ((data.get("data") or {}).get("repository") or {}).values():
                if node:
                    kinds = [
                        (parse_ts(e["createdAt"]),
                         "added" if e.get("__typename") == "AddedToMergeQueueEvent" else (e.get("reason") or "").lower())
                        for e in node["timelineItems"]["nodes"]
                        if e and e.get("createdAt")
                    ]
                    # By time only: a dequeue and a re-add in one second keep the timeline's order.
                    out[node["number"]] = sorted((k for k in kinds if k[1] != "merged"), key=lambda k: k[0])
    except (OSError, http.client.HTTPException, ValueError, KeyError, TypeError) as err:
        print(f"::warning::merge-queue events not read: {err}")
        return {}
    return out


def collect_rollups(api: Api, now: datetime, login: str) -> tuple[list[dict], dict[int, list[int]]]:
    """(failures, {rollup: members}) of the train's rollup pull request runs in
    the breaker window. Closed rollups count: the train closes a red one
    within a tick. A failed read is logged and counts nothing, so the queue's
    own trips are still filed."""
    try:
        prune_run_caches(api, now - BREAKER_WINDOW)
        since = iso(now - STATS_WINDOW)  # a rollup lives at most one train loop
        issues = api.get_all(
            f"/issues?labels={urllib.parse.quote(TRAIN_ROLLUP_LABEL)}&state=all&since={since}&per_page=100"
        )
        rollups = rollup_members(issues, login)
        runs, jobs_by_run = [], {}
        for wf in DEV_PUSH_WORKFLOWS if rollups else ():
            for r in list_runs(api, wf, now - BREAKER_WINDOW, now, event="pull_request"):
                if matching_rollup(r, rollups, api.repo) and wants_jobs(
                    r, now, breaker_only=True
                ):
                    runs.append(r)
                    jobs_by_run[r["id"]] = run_jobs(api, r, now)
    except (OSError, http.client.HTTPException, ValueError, KeyError) as err:
        print(f"::warning::rollup runs not read: {err}")
        return [], {}
    members = {v["pr"]: v["members"] for v in rollups.values()}
    return rollup_failures(runs, jobs_by_run, rollups, api.repo), members


def collect_dev(api: Api) -> tuple[list[dict], list[dict]]:
    """(runs, failures) of the two newest finished dev push runs of each queue
    suite; runs holds only the newest. A green newest run clears a dev trip,
    so the run before it is read only when the newest failed."""
    runs, failures = [], []
    for wf, prefix in DEV_PUSH_WORKFLOWS.items():
        done = []
        for page in range(1, DEV_PUSH_PAGES + 1):
            listing = api.get(f"/actions/workflows/{wf}/runs?event=push&branch=dev&status=completed&per_page=20&page={page}")
            batch = listing.get("workflow_runs") or []
            done += [r for r in batch if r.get("conclusion") in ("success", "failure")]
            if len(done) >= 2 or len(batch) < 20:
                break
        done.sort(key=lambda r: r["created_at"], reverse=True)
        if not done:
            continue
        runs.append(done[0])
        for rank, run in enumerate(done[:2]):
            if run["conclusion"] != "failure":
                break
            jobs = {run["id"]: api.get_all(f"/actions/runs/{run['id']}/jobs?filter=latest&per_page=100", "jobs")}
            failures += queue_failures([run], jobs, prefix, dev=True, prior=rank == 1)
    return runs, failures


def pr_details(api: Api, numbers: list[int]) -> dict[int, dict]:
    """{pr: {"body", "engine", "quality"}} in batches of 25 per GraphQL query."""
    owner, name = api.repo.split("/")
    out: dict[int, dict] = {}
    numbers = sorted(set(numbers))
    for i in range(0, len(numbers), 25):
        fields = " ".join(
            f"p{n}: pullRequest(number: {n}) {{ number body author {{ login }} "
            "reviews(last: 20) { nodes { databaseId body submittedAt author { login } } } "
            "comments(last: 50) { nodes { body author { login } } } }"
            for n in numbers[i:i + 25]
        )
        data = api.graphql(f'{{ repository(owner: "{owner}", name: "{name}") {{ {fields} }} }}')
        for node in ((data or {}).get("data") or {}).get("repository", {}).values():
            if node:
                reviews = node["reviews"]["nodes"]
                writers = api.writers({reviewer(r) for r in reviews if REVIEW_MARKER in (r.get("body") or "")})
                out[node["number"]] = {
                    "body": node.get("body") or "",
                    "engine": review_engine(reviews, writers),
                    "quality": review_quality(
                        reviews, node["comments"]["nodes"], (node.get("author") or {}).get("login") or "", writers
                    ),
                }
    return out


def open_pr_mergeables(api: Api) -> list[str]:
    out, cursor = [], None
    owner, name = api.repo.split("/")
    for _ in range(5):
        after = f', after: "{cursor}"' if cursor else ""
        q = (f'{{repository(owner:"{owner}", name:"{name}"){{pullRequests(states:OPEN, first:100{after})'
             "{pageInfo{hasNextPage endCursor} nodes{mergeable}}}}")
        page = api.graphql(q)["data"]["repository"]["pullRequests"]
        out += [n["mergeable"] for n in page["nodes"]]
        if not page["pageInfo"]["hasNextPage"]:
            break
        cursor = page["pageInfo"]["endCursor"]
    return out


def git_first_parent(n: int) -> list[dict]:
    out = subprocess.run(
        ["git", "log", "--first-parent", f"-{n}", "--format=%H%x1f%P%x1f%s%x1f%b%x1e", "origin/dev"],
        check=True, capture_output=True, text=True,
    ).stdout
    commits = []
    for rec in out.split("\x1e"):
        if rec.strip():
            sha, parents, subject, body = (rec.strip("\n").split("\x1f") + ["", "", ""])[:4]
            commits.append({"sha": sha.strip(), "parents": parents.split(), "subject": subject, "body": body})
    return commits


def open_breaker_issues(api: Api) -> list[dict]:
    """Open issues with the base-red label (the listing also returns pull requests)."""
    items = api.get_all(f"/issues?labels={BREAKER_LABEL}&state=open&per_page=100")
    return [i for i in items if "pull_request" not in i]


def closed_breaker_issues(api: Api, now: datetime) -> list[dict]:
    """Base-red issues closed and updated inside the stats window; the listing carries closed_by."""
    items = api.get_all(f"/issues?labels={BREAKER_LABEL}&state=closed&since={iso(now - STATS_WINDOW)}&per_page=100")
    return [i for i in items if "pull_request" not in i]


def signal_breaker(api: Api, breaker: list[dict], issues: list[dict]) -> list[dict]:
    """Label plus one open tracking issue per failing job; never twice for the same job.

    Returns the entries that are new (no open issue yet), each with the
    number of the issue filed for it.
    """
    open_titles = {i["title"] for i in issues}
    new = [b for b in breaker if BREAKER_TITLE + b["job"] not in open_titles]
    if not new:
        return []
    try:
        api.call("POST", f"/repos/{api.repo}/labels", {"name": BREAKER_LABEL, "color": "b60205",
                 "description": "Same job failing on several merge-queue PRs"})
    except urllib.error.HTTPError:
        pass  # label exists
    for b in new:
        b["issue"] = (api.call("POST", f"/repos/{api.repo}/issues", {
            "title": BREAKER_TITLE + b["job"], "labels": [BREAKER_LABEL],
            "body": f"`{b['job']}` failed on {trip_where(b)}. "
                    "Groups behind a failing entry are not counted.\n"
                    "Likely a base problem, not the PRs. The batch train pauses while this issue is open. "
                    "The breaker closes it when the job stops tripping and a later queue build passes; "
                    "close it yourself once the base is green.",
        }) or {}).get("number")
    return new


def close_resolved(api: Api, resolved: list[dict]) -> None:
    for r in resolved:
        api.call("POST", f"/repos/{api.repo}/issues/{r['number']}/comments", {
            "body": f"`{r['job']}` no longer trips the breaker, and queue build {r['run']} passed after its last failure. Closing.",
        })
        api.call("PATCH", f"/repos/{api.repo}/issues/{r['number']}", {"state": "closed", "state_reason": "completed"})


def trip_where(b: dict) -> str:
    where = [f"{len(b['prs'])} independent merge-queue or rollup PRs ({', '.join(f'#{n}' for n in b['prs'])})"] if b["prs"] else []
    dev = {1: ["the newest dev push run"], 2: ["the two newest dev push runs"]}.get(b.get("dev"), [])
    return " and ".join(where + dev)


def breaker_line(b: dict) -> str:
    return f":rotating_light: base looks red: `{b['job']}` failed on {trip_where(b)}"


def post_slack(url: str, text: str) -> None:
    req = urllib.request.Request(url, data=json.dumps({"text": text}).encode(), headers={"Content-Type": "application/json"})
    urllib.request.urlopen(req, timeout=30).read()


def run_breaker(api: Api, now: datetime, runs, failures, jobs_by_run, dry: bool) -> tuple[list[dict], list[dict]]:
    """(tripped, new trips). Files new trips and closes resolved ones unless dry."""
    dev_runs, dev_failures = collect_dev(api)
    rollup_fails, members = collect_rollups(api, now, os.environ.get("DEVFLOW_TRAIN_LOGIN") or TRAIN_LOGIN)
    for f in failures:
        # A rollup in the queue stands for its members, as its own runs do.
        if f.get("pr") in members:
            f["members"] = members[f["pr"]]
    events = queue_events(api, {pr_number(r) for r in runs} - {None}) if failures and runs else {}
    counted = independent(failures, runs, jobs_by_run, events) + rollup_fails + dev_failures
    breaker = detect_breaker(after_manual_close(counted, manual_closes(closed_breaker_issues(api, now))), now)
    issues = open_breaker_issues(api)
    # Every failure, cascades too, dates the last bad build; a green dev push counts as green.
    resolved = resolved_trips(issues, breaker, failures + rollup_fails + dev_failures, runs + dev_runs)
    for r in resolved:
        print(f"base health: {r['job']} recovered (queue build {r['run']} passed)")
    if dry:
        return breaker, []
    new = signal_breaker(api, breaker, issues) if breaker else []
    close_resolved(api, resolved)
    return breaker, new


def main(argv: list[str]) -> int:
    dry = "--dry-run" in argv
    breaker_only = "--breaker-only" in argv
    # The public base-red issues and the Slack posts start only with
    # DEVFLOW_HEARTBEAT=live; until then a tick writes its job summary only.
    live = os.environ.get("DEVFLOW_HEARTBEAT") == "live"
    slack = os.environ.get("SLACK_WEBHOOK_URL") if live else None
    repo, token = os.environ["GITHUB_REPOSITORY"], os.environ["GITHUB_TOKEN"]
    api, now = Api(repo, token), datetime.now(timezone.utc)
    runs, failures, jobs_by_run = collect_queue(api, now, breaker_only)
    if not live:
        print("DEVFLOW_HEARTBEAT is not live: no base-red issue and no Slack post.")
    # Every push and every queue build: a new trip is filed once (the open
    # issue is the dedupe), and only that is posted.
    breaker, new = run_breaker(api, now, runs, failures, jobs_by_run, dry or not live)
    if breaker_only:
        print("\n".join(breaker_line(b) for b in breaker) or "base health: no trip")
        if new and slack:
            post_slack(slack, "\n".join(breaker_line(b) for b in new))
        return 0
    stats = queue_stats(runs, jobs_by_run, now)
    commits = git_first_parent(ESCAPE_HISTORY)
    window = [land["own"] for land in map(landing, commits[:ESCAPE_WINDOW]) if land["own"]]
    tight_now = os.environ.get("APPROVAL_MODE_TIGHT") == "1"
    first = escape_rate(commits, tight_now=tight_now)
    details = pr_details(api, window + [r for e in first["escapes"] for r in e["refs"]])
    esc = escape_rate(commits, details, tight_now)
    # Culprits found only through a description need their engine too.
    late = {r for e in esc["escapes"] for r in e["refs"]} - set(details)
    if late:
        details.update(pr_details(api, sorted(late)))
        esc = escape_rate(commits, details, tight_now)
    landings = len(api.get_all(f"/commits?sha=dev&since={iso(now - timedelta(hours=1))}&per_page=100"))
    dirty = dirty_share(open_pr_mergeables(api))
    try:
        flaky = collect_flaky(api, now, runs, failures, jobs_by_run, commits)
    except (OSError, http.client.HTTPException, ValueError) as err:
        # The flaky list is a report: its failure must not stop the digest or
        # the tight-mode write below.
        print(f"::warning::flaky jobs not read: {err}")
        flaky = []
    text = render_digest(landings, stats, esc, dirty, breaker, flaky, quality_by_engine(details, window))
    print(text)
    for e in esc["escapes"]:
        print(f"  escape {e['kind']}: #{e['pr']} {e['subject'][:90]} -> {', '.join(f'#{n}' for n in e['refs']) or 'no PR named'}")
    if dry:
        return 0
    if esc["tight"] != tight_now:
        # A person sets the variable: the tick has no token that can write it.
        want = "1" if esc["tight"] else "0"
        print(f"::warning::escape rate {pct(esc['rate'])}: a person should set {VARIABLE_NAME}={want}")
    if slack:
        post_slack(slack, text)
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
