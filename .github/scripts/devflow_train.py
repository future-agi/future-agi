"""Batch train for the dev merge queue (devflow-train.yml).

GitHub's merge queue runs the full CI once per queue entry. The train puts
several approved pull requests into ONE entry: a rollup pull request whose
head is dev plus each member head, merged in order by GitHub's merges API
with no other change. The rollup's own pull_request run is the full internal
suite (merge groups run without the private EE package); the queue then
tests and lands it like any other entry. The queue stays the only writer to
dev and nobody bypasses a rule.

One tick reads GitHub, plans, and (live mode only) acts:

1. Open rollups. The members come from the rollup's merge commits, never
   from its editable body, and each merge must be one GitHub signed for the
   train App (merge_chain). A member that moved, closed, or now fails any
   admission rule (a red check, a lost approval, a hold label, enqueued
   alone) makes the rollup stale: close it and let the rest re-batch. While
   the rollup is in the queue only a moved head, a lost approval or a hold
   label dequeues it; its own run on the union decides the rest. A member
   whose checks are only running again waits. A rollup with a commit that is
   not such a merge was pushed to by someone: close it. A rollup waits for
   an approval on its head by a person with write access who authored no
   member, or by the approver App (DEVFLOW_TRAIN_AUTO_APPROVE asks it, in a
   separate job). Once approved and every check is green, the train enqueues
   it with enqueuePullRequest(expectedHeadOid). One the train enqueued that
   left the queue with no removal event (pausing the queue ruleset wipes the
   queue silently) is enqueued again the same way, and the log says so:
   "missing from the queue with no removal event: re-enqueued". With no
   merge queue on dev it pauses: no new rollup and no enqueue. A person's removal from the
   queue closes the rollup and labels its members train:hold. Only a
   required check can blame members. A red check that is not required
   never holds a rollup: once its required checks are green and the other
   runs finished, it enqueues with one alert comment that names the red
   check. The train's own plan run never holds a rollup. A rollup whose
   required checks failed has its failed jobs re-run once on the same head,
   infra or not (the CI infra signatures label the re-run `infra` or
   `flake`; a pass is recorded as passed on retry), unless a failed job's
   log shows the backend's in-job retry of its failed tests ran and failed
   too: that red is a test's, and a re-run repeats it, so it splits at
   once. One the queue removed red is enqueued again once. After that it
   splits in halves of any size (bisection must reach the red member), and
   a red single member leaves with train:red. A red single
   member whose failed job also fails on dev's newest finished push run is
   held instead (the breaker may not have tripped yet): no train:red, and
   its rollup is rebuilt once dev passes that job. A red rollup whose failed
   job dev also failed when its run started (dev's finished push runs just
   before and after that start), and that dev passes now, is rebuilt on the
   new dev with nothing dropped: no re-run, split or eviction. A rollup removed for a
   conflict is rebuilt on the new dev. While an open issue carries the
   base-red label, no rollup starts, and a red one is closed without a
   split. Closing a rollup cancels the unfinished workflow runs on its
   head. A rollup about to enqueue that holds a member whose new migration
   number dev now has is rebuilt without it. An entry the queue builds that
   still waits for its checks STUCK_MINUTES after the first workflow run on its group commit started gets one
   Slack line (DEVFLOW_HEARTBEAT=live): alert only. A live tick first
   runs the base-health breaker (devflow_tick.py), so rollup-only traffic
   trips it too. It files and closes base-red issues
   only with DEVFLOW_HEARTBEAT=live, else it logs; a trip it files pauses
   the same tick.
2. Candidates: open, non-draft pull requests into dev that GitHub reports
   approved with every check green (one search), plus every member of an
   open rollup. No label admits them. A candidate rides the train when its
   head has an approval by a person with write access who is not the
   author, or by the approver App (DEVFLOW_APPROVER_BOT: the admin, trusted
   or low-tier rule); a devflow verdict on the head that is not a pass, or
   medium without a person, holds it. Holds: a hold label (train:hold,
   needs-human, autopilot-high), train:red on that head, train:conflict on
   that head and dev, mergeability not known clean, auto-merge already on,
   already queued, a new migration whose number its app already has on dev,
   in an open rollup or in the queue (it gets train:migration-clash and one
   comment asking for a renumber). Forks, reverts, high-risk or code-owned
   paths and a high verdict go to the queue alone: the train App turns on
   auto-merge (merge commit) once per head.
3. Batches. Each rollup fills up to MAX_BATCH, in order, before the next
   opens (a rollup costs one full run whatever its size), as many as the
   free slots allow (DEVFLOW_TRAIN_MAX_ROLLUPS minus the rollups still
   building or waiting for an approval; a rollup in the queue holds no slot,
   and DEVFLOW_TRAIN_MAX_QUEUED_ROLLUPS caps all open rollups; unset, that
   cap is MAX_ROLLUPS plus the queue's build width, or plus 16 if the width
   is not read). Every tick logs both limits, and with no free slot the one
   that binds. The last rollup opens if it keeps MIN_BATCH members. A
   remainder below that waits for more. Once one of its members has waited
   DEVFLOW_TRAIN_MAX_WAIT_MIN from the later of its approval and its last
   check, the rollup before it gives it members if it can keep MIN_BATCH,
   and the remainder opens as one more rollup; else, with a slot free, each
   waited member goes to the queue alone. With every slot taken it waits
   for one. Two members
   that each add a migration to the same app never share a tick's batches:
   together they would leave two migration leaves.
4. Adoption (DEVFLOW_TRAIN_ADOPT_QUEUED=true). A pull request its author
   enqueued alone that would ride if it were not queued fills the batches
   after the others: QUEUED, not jumped or solo, at least one build round
   behind every entry GitHub builds, back of the queue first, at most
   DEVFLOW_TRAIN_MAX_ADOPT_PER_TICK, once per head. Its mergeability may
   be UNKNOWN (GitHub stops working it out for a queued pull request once
   dev moves); only CONFLICTING holds it. The train builds the rollup from
   its head first and dequeues it after, then comments where it went, so a
   kill leaves it queued or in a rollup. A merge conflict leaves it queued
   with no label. A failed dequeue pauses adoption for ADOPT_PAUSE_SECONDS,
   gives back the batch's dequeued ones and closes the rollup (it stays
   open if one cannot be enqueued again).
5. Conflict check (DEVFLOW_TRAIN_CONFLICT_CHECK: off, log or on). Before a
   rollup is built, git merge-tree in a bare, blobless clone of dev replays
   the queue: the last merge group GitHub built (else dev's tip), the QUEUED
   heads behind it, the open rollups not yet queued, this tick's splits and
   solos, then each batch member in order. A member that conflicts leaves
   its batch and waits until dev or its head moves; a batch left below
   MIN_BATCH waits a tick. An own rollup UNMERGEABLE in the queue with no
   group commit for UNMERGEABLE_SECONDS is rebuilt. "log" only prints what it
   would do. Any
   git failure leaves the plan as it was. Nothing is pushed: rollups are
   still built by GitHub's merges API.

6. Stale queue runs (live only). After its actions a tick reads the
   queue's group commits again and cancels up to STALE_RUNS_PER_TICK
   unfinished merge_group runs, each over STALE_RUN_MINUTES old, whose head
   is none of them: a wipe or a removal left them running ahead of live
   groups. An unread queue or run listing cancels nothing.

Dark mode (the default) only prints the plan. Live mode needs the train App
(TRAIN_APP_ID, TRAIN_APP_PRIVATE_KEY: branch, merges, pull request, labels,
comments, enqueue, auto-merge, dequeue, close) and GITHUB_TOKEN (GH_TOKEN:
reads, re-runs, the approval dispatch, the breaker's issues). Neither token
approves; `approve-rollup` runs in its own job with the approver App. The
script mints the App's installation token itself and again before it
expires, so one live run can keep ticking for hours. No pull request code
runs here: the checkout is dev's.

Culprit prediction (DEVFLOW_TRAIN_CULPRIT_MODE: off, the default, log or
on). A rollup that splits on a test red (classify_failure "test") gets a
predicted red member (rank_suspects): the files of the tests that failed
their in-job retry, and the frames of their tracebacks, matched against
each member's changed files. In log mode the split goes ahead unchanged.
In on mode a prediction whose confidence is in
DEVFLOW_TRAIN_CULPRIT_ON_CONFIDENCE (default "high") splits the rollup
into the predicted member alone and the rest instead of halves: the
member leaves with train:red only if its own rollup is red, and a red
rest is bisected as before, so a wrong call costs one round and never
evicts a green member. The halves, and their halves, carry the prediction
in their manifest ("culprit"); only the first red of a lineage predicts.
When bisection isolates a member on a test red, its train:red comment
gets a devflow-train:culprit marker with the prediction and that member,
and culprit-report counts the markers. It reads nothing more: the tick
already has the logs and the files. culprit-backtest runs the same rule
over the rollups that split since a date, from their kept logs.

    python3 -I .github/scripts/devflow_train.py tick [--mode dark|live] [--loop-minutes N]
    python3 -I .github/scripts/devflow_train.py approve-rollup --pr N
    python3 -I .github/scripts/devflow_train.py parity --candidate SHA --landed SHA
    python3 -I .github/scripts/devflow_train.py culprit-report [--days N]
    python3 -I .github/scripts/devflow_train.py culprit-backtest --since ISO [--budget N]

State lives only in GitHub (labels, the rollup's merge commits, counters in
the rollup body, marker comments), so every tick rebuilds it and a crash loses nothing.
A live loop's job log is not readable until the run ends, so after each tick
it rewrites one status record: the body of the issue labelled
devflow:train-status (filed once), with the tick's time, when the next tick
is due, the queue entries, the free slots and why, and each rollup's action
and reason. One write a tick; a failed write only warns. A live run
that exits on an error posts one Slack line when DEVFLOW_HEARTBEAT=live.
"""

from __future__ import annotations

import argparse
import base64
import calendar
import http.client
import json
import os
import re
import subprocess
import sys
import tempfile
import time
import urllib.error
import urllib.parse
import urllib.request
from datetime import UTC, datetime

# The base-health breaker is the sibling devflow_tick.py, and -I leaves the
# script's directory off sys.path. A checkout without it runs no breaker.
sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
try:
    import devflow_tick
except ModuleNotFoundError as err:
    if err.name != "devflow_tick":
        raise
    devflow_tick = None
# The approval floor and the hold label are B1's; the members of a rollup come
# from git (merge_chain), the same walker the merge-queue gate uses. A GCE
# shard's lost pool runner is the routing script's rule (gce_route).
import devflow_approval  # noqa: E402
import gce_route  # noqa: E402
import merge_chain  # noqa: E402

SCHEMA = "devflow-train/v1"
MANIFEST_MARKER = "<!-- devflow-train:v1 -->"
RED_MARKER = re.compile(
    r"<!--\s*devflow-train:red\s+pr=(\d+)\s+sha=([0-9a-f]{40})\s*-->"
)
VERDICT_MARKER = "<!-- devflow-review:v1 -->"
# reviewer-assigner names the reviewer it asked, as github-actions[bot].
ASSIGN_MARKER = re.compile(r"<!--\s*devflow-assigned:v1\b([^>]*)-->")
JSON_BLOCK = re.compile(r"```json\s*\n(.*?)\n\s*```", re.DOTALL)
MIGRATION = re.compile(r"^(?P<app>.+)/migrations/(?P<num>\d{4})_[^/]+\.py$")
# Train App comments that carry state: a conflict while building a rollup
# (the member head and the dev commit it was merged onto), a head sent to
# the queue alone, and a migration clash already reported on a head.
CONFLICT_MARKER = re.compile(
    r"<!--\s*devflow-train:conflict\s+pr=(\d+)\s+sha=([0-9a-f]{40})\s+base=([0-9a-f]{40})\s*-->"
)
SOLO_MARKER = re.compile(r"<!--\s*devflow-train:solo\s+pr=(\d+)\s+sha=([0-9a-f]{40})\s*-->")
ADOPT_MARKER = re.compile(r"<!--\s*devflow-train:adopted\s+pr=(\d+)\s+sha=([0-9a-f]{40})\s*-->")
CLASH_MARKER = re.compile(
    r"<!--\s*devflow-train:migration-clash\s+pr=(\d+)\s+sha=([0-9a-f]{40})\s*-->"
)
# Singleton split child closed while dev was red: not proved guilty (no
# train:red), but quarantined to solo on this head so it cannot poison another
# large batch if it is a repeat offender.
SUSPECT_MARKER = re.compile(
    r"<!--\s*devflow-train:suspect\s+pr=(\d+)\s+sha=([0-9a-f]{40})\s*-->"
)
# The outcome of a culprit prediction (culprit_step), on the train:red
# comment of the member that bisection isolated.
CULPRIT_MARKER = re.compile(
    r"<!--\s*devflow-train:culprit\s+origin=(\S+)\s+predicted=(\d+|none)"
    r"\s+confidence=(\w+)\s+actual=(\d+)\s*-->"
)

# Declarative inventory files on devflow_approval's human-approval floor that
# execute no code and are validated by CI tests. Human write-access approval
# stays mandatory (devflow_approval.py is untouched), while once approved by a
# person they may ride batches under the boarder's file-overlap mutex.
TRAIN_BATCHABLE_FLOOR_FILES = frozenset(
    {
        "e2e/scripts/fixtures/backend-request-sites.tsv",
        "deploy/update/clickhouse-sources.json",
    }
)

# Lane classification & risk-aware batch sizing (Commit 2 smart boarder).
CACHE_BUSTER_FILES = frozenset(
    {
        "uv.lock",
        "pyproject.toml",
        "yarn.lock",
        "package.json",
        "pnpm-lock.yaml",
        "docker-bake.hcl",
    }
)
CACHE_BUSTER_PREFIXES = (
    "e2e/stack/",
    "deploy/helm/",
    "deploy/standalone/",
    "futureagi/.ci/",
    ".github/workflows/",
    ".github/actions/",
    ".github/scripts/",
)
MIGRATION_PATH = re.compile(r"(^|/)migrations/\d+[^/]*\.py$")
STALE_AGE_SECONDS = 24 * 3600
LARGE_PR_LOC = 1000
HEAVY_PR_FILES = 100
RISKY_BATCH_CAP = 3
MIGRATION_BATCH_CAP = 3

ROLLUP_LABEL = devflow_approval.ROLLUP_LABEL
RED_LABEL = "train:red"
CONFLICT_LABEL = "train:conflict"
STALE_LABEL = "train:stale"
CLASH_LABEL = "train:migration-clash"
HIGH_LABELS = ("needs-human", "autopilot-high")
# The base-health breaker (devflow_tick.py) files an open issue with this
# label per job that fails across queue builds: "Base looks red: <job>".
BASE_RED_LABEL = "base-red"
BRANCH_PREFIX = devflow_approval.TRAIN_BRANCH_PREFIX
# This workflow; a live run dispatches it on dev to ask for a rollup approval.
WORKFLOW_FILE = "devflow-train.yml"
# A pull request the train sends to the queue alone meets no rollup, and merge
# groups run without the private package. An ordinary pull request's Backend
# CI run can leave out the Metrics legs (ci_scope.py METRICS_INPUTS), so
# Live.solo first needs a green run of this workflow on the head with them.
# The ci:full label re-runs it with the full suite (backend-ci-full-label.yml).
# Nothing reads the label to admit a pull request.
BACKEND_CI_FILE = "backend-ci.yml"
CI_FULL_LABEL = "ci:full"
METRICS_SHARD = re.compile(r"metrics shard \d+")
CHECKS_NOT_GREEN = "checks not green: "
# statusCheckRollup.state of every check and status on a head, required or not.
ROLLUP_PENDING = ("PENDING", "EXPECTED")
HOLD_LABEL = devflow_approval.HOLD_LABEL
# A person decides: none of these rides the train or goes to the queue by it.
HOLD_LABELS = (HOLD_LABEL, *HIGH_LABELS)
BASE = "dev"
WRITE = {"admin", "write"}
# Tier contract v2: ordinal, and anything else (case, empty, null) is high.
TIERS = ("low", "medium", "high")
ACTIONS_LOGIN = "github-actions"
POLICY_FILE = ".github/pr-autopilot.yml"
# A path with a code owner needs that owner's review, which the bot's
# approval never gives: the pull request goes alone.
CODEOWNERS_FILE = ".github/CODEOWNERS"
# Files only release-please writes: pr-title-lint.yml's guard fails any pull
# request that edits one (test_devflow_train.py pins the two lists equal).
# The guard is not required, so the train holds such a pull request itself.
RELEASE_PLEASE_FILES = ("CHANGELOG.md",)
# Failures a retry can fix, shared with registry-retry.sh. on_red re-runs the
# failed jobs of a red rollup once, infra or not, unless classify_failure
# calls it a test red (a failed job's in-job test retry failed too and its
# log tail matches no infra signature): that rollup splits at once, and a
# single member leaves. A match also labels the re-run: `infra` when every
# failed job matches, else `flake` (the manifest's `retried`, and the
# passed-on-retry note). Without the file on dev, nothing counts as infra.
SIGNATURES_FILE = ".github/ci-infra-signatures.json"
INFRA_CLASSES = {"rate_limit", "transient", "apt"}
POSIX_CLASSES = {
    "[:space:]": r"\s",
    "[:digit:]": r"\d",
    "[:alpha:]": "a-zA-Z",
    "[:alnum:]": "a-zA-Z0-9",
    "[:upper:]": "A-Z",
    "[:lower:]": "a-z",
}
LOG_TAIL_LINES = 400
# Failed job logs kept in memory (GitHub.job_logs): a red rollup fails a few
# shards, and a tick rarely sees more than three red rollups.
LOG_CACHE_JOBS = 32
# backend-ci.yml's shard step re-runs its 1 to 10 failed tests once in the
# same job and opens this group; a pass there warns PASSED_ON_RETRY and the
# shard passes. A failed job with the group and no such warning failed its
# tests twice. The echoed step script says "$failed", never a number.
TEST_RETRY = re.compile(r"Retry of \d+ failed test\(s\)")
PASSED_ON_RETRY = re.compile(r"test\(s\) failed, then passed on retry")
# Dev's push runs of the suite a red rollup failed: the queue calls
# backend-ci.yml as "backend", so its jobs read "backend / <job>".
DEV_TWINS = {"backend-queue-ci.yml": ("backend-ci.yml", "backend / ")}
# Backend shards that ran on the GCE runner pool are in a separate "Backend
# GCE shards" run (backend-queue-gce.yml, workflow_dispatch) under the very
# names the hosted shards have in the queue run ("backend / <suite> shard
# <n>"). The queue run's watchdog job chose the pool (its GCE_MARKER_STEP
# succeeded; a watchdog that chose hosted succeeds with that step skipped),
# and the GCE run's run-name names the queue run and attempt. failed_jobs()
# folds those shard jobs into the queue run, so they map to dev's
# backend-ci.yml like hosted ones. A shard job whose pool runner was lost
# (gce_route.runner_lost: spot preemption) is not folded: it is not the
# member's red, nor dev's. The same names and rule as devflow_tick.py's
# (test_devflow_train.py pins them equal).
GCE_WORKFLOW = "backend-queue-gce.yml"
GCE_WATCHDOG = "backend / GCE shards"
GCE_MARKER_STEP = "Shards run on the GCE pool"
GCE_TITLE = "Backend GCE shards for run {run} attempt {attempt}"
GCE_SHARD_PREFIX = "backend / "


def chose_gce(jobs: list) -> bool:
    """The queue run's GCE watchdog chose the pool leg: exactly one watchdog
    job, concluded success, with exactly one GCE_MARKER_STEP that succeeded
    (devflow_tick.routed_to_gce and gce_route.watchdog_leg, the same rule)."""
    found = [job for job in jobs if job.get("name") == GCE_WATCHDOG]
    if len(found) != 1 or found[0].get("conclusion") != "success":
        return False
    steps = found[0].get("steps")
    markers = (
        [s for s in steps if isinstance(s, dict) and s.get("name") == GCE_MARKER_STEP]
        if isinstance(steps, list)
        else []
    )
    return len(markers) == 1 and markers[0].get("conclusion") == "success"


# Pages of dev push runs read to find the newest finished one: a burst of
# cancelled runs can fill the first page.
DEV_PUSH_PAGES = 5
# A member head's check runs are read again only when the head moves, while
# a check is not green, or after this long (a person may re-run a check).
CHECK_CACHE_SECONDS = 900
# Below this many calls left in a rate limit window, wait for its reset.
RATE_FLOOR = 200
# A long loop reads the policy files and required checks on dev again.
CONFIG_SECONDS = 600
# Failed ticks that are not transient (transient_error), since the last
# good tick, before a live loop stops with the error. A transient failure
# never counts: the loop waits up to TRANSIENT_WAIT_SECONDS and ticks again.
MAX_FAILED_TICKS = 3
TRANSIENT_WAIT_SECONDS = 600
# How long a re-run red rollup waits for its required checks to report again
# before the old failure counts (red_signal). Well above the slowest
# required workflow's run (50 to 80 min for a full suite).
RETRY_WAIT_SECONDS = 3 * 3600
# An unapproved rollup asks the approver App's job again after this long.
ASK_AGAIN_SECONDS = 30 * 60
# After GitHub refuses a dequeue, the loop adopts nothing for this long.
ADOPT_PAUSE_SECONDS = 30 * 60
# A queue entry GitHub builds that still waits for its checks this long
# after its group commit gets one Slack line (a startup_failure run never
# reports its checks; the queue's own timeout is 240 min). A queue build
# takes about 53 min (median, 7 Dec 2026).
STUCK_MINUTES = 90
# GitHub refusing the train App's merge of one member into a rollup (403:
# the App may lack a permission the member's files need, such as
# workflows). That member goes to the queue alone; the rest ride on.
REFUSED_MERGE = (403, 422)
# What a GitHub call raises: an error answer, a network failure or timeout
# (OSError), or a broken HTTP answer.
WRITE_ERRORS = (RuntimeError, OSError, http.client.HTTPException)
# A merge_group run is stale when its head is no queue entry's group commit:
# a wipe (a paused queue ruleset) or a removal left it running, ahead of live
# groups on the runners (8 Dec 2026: 59 of 93 such runs were stale). The
# loop cancels at most STALE_RUNS_PER_TICK a tick, each older than
# STALE_RUN_MINUTES (a group built after the queue was read is younger).
# The CI workflows' own cancel-in-progress (one queue ref, a newer commit)
# covers a group the queue rebuilds; a wipe re-enqueues on new refs.
STALE_RUN_MINUTES = 5
STALE_RUNS_PER_TICK = 30
STALE_RUN_STATES = ("queued", "in_progress", "waiting", "pending", "requested")
# Pages of 100 unfinished runs read per status: a 16-wide queue keeps 200 or
# more live merge_group runs, newest first, ahead of the stale ones.
STALE_RUN_PAGES = 5
# Pages of 100 comments read for a pull request with more than 50.
OLD_COMMENT_PAGES = 3
# Pages of the fresh queue read; more entries than this reads as unknown.
QUEUE_OID_PAGES = 5

# The live loop's status record: the body of ONE issue with this label,
# edited once a tick (Live.publish_status). The job log is not readable while
# the loop runs, so this is where "slow or stuck?" is answered.
STATUS_LABEL = "devflow:train-status"
STATUS_TITLE = "Batch train: live status"
# An issue body holds 65,536 characters.
STATUS_LIMIT = 60_000


def env_int(name: str, default: int) -> int:
    value = os.environ.get(name, "").strip()
    return int(value) if value else default


class Config:
    def __init__(self, high_globs=None, **overrides):
        self.max_batch = env_int("DEVFLOW_TRAIN_MAX_BATCH", 6)
        self.risky_batch_cap = env_int("DEVFLOW_TRAIN_RISKY_BATCH_CAP", RISKY_BATCH_CAP)
        # A rollup costs its own full run: fewer members than this go to the
        # queue alone after max_wait_min instead.
        self.min_batch = env_int("DEVFLOW_TRAIN_MIN_BATCH", 3)
        # At 2 to 4 merges an hour, 3 ready pull requests rarely meet within
        # 20 min: a short wait sends most of them alone.
        self.max_wait_min = env_int("DEVFLOW_TRAIN_MAX_WAIT_MIN", 120)
        # Rollups building: running their own CI or waiting for an approval.
        # A rollup in the merge queue holds no slot: with a queue days deep,
        # queued rollups would hold every slot and nothing else would move.
        self.max_rollups = env_int("DEVFLOW_TRAIN_MAX_ROLLUPS", 4)
        # A safety cap on open rollups, building and queued together. Unset
        # (None), it is max_rollups plus the queue's build width (queued_cap):
        # a fixed default of 12 under 12 slots and a 16-wide queue let no new
        # rollup start with 15 open (8 Dec 2026).
        self.max_queued_rollups = env_int("DEVFLOW_TRAIN_MAX_QUEUED_ROLLUPS", None)
        # APPROVAL_MODE_TIGHT=1: the minimum final tier is medium.
        self.tight = os.environ.get("APPROVAL_MODE_TIGHT", "") == "1"
        self.train_login = bot_login(
            os.environ.get("DEVFLOW_TRAIN_LOGIN") or devflow_approval.TRAIN_LOGIN
        )
        # The approver App's login: its approval on a head counts like a
        # person's. Unset, only people count; never github-actions, which any
        # workflow on any branch can act as.
        self.approver = bot_login(os.environ.get("DEVFLOW_APPROVER_BOT") or "").lower()
        # The approver App approves a rollup whose chain GitHub signed
        # (approve-rollup). Off unless the variable is exactly "true".
        self.auto_approve = os.environ.get("DEVFLOW_TRAIN_AUTO_APPROVE", "") == "true"
        # Take approved, green pull requests that wait in the merge queue,
        # back of the queue first, into rollups (adoptable). Off unless the
        # variable is exactly "true": the train App's dequeue is unproven
        # until the pilot.
        self.adopt_queued = os.environ.get("DEVFLOW_TRAIN_ADOPT_QUEUED", "") == "true"
        self.max_adopt = env_int("DEVFLOW_TRAIN_MAX_ADOPT_PER_TICK", 12)
        # Test each batch with git merge-tree against the queue and the open
        # rollups (defer_conflicts): "log" only prints what it would defer,
        # "on" defers. Anything else is off.
        mode = os.environ.get("DEVFLOW_TRAIN_CONFLICT_CHECK", "").strip()
        self.conflict_check = mode if mode in ("log", "on") else "off"
        # The bare, blobless clone of dev that the workflow makes for it.
        self.git_dir = os.environ.get("DEVFLOW_TRAIN_GIT_DIR", "")
        # Predict the red member of a rollup that splits on a test red
        # (culprit_step). "log" only records it; "on" also tests the
        # predicted member alone first when its confidence is one of
        # culprit_on_confidence (comma separated). Anything else is off.
        mode = os.environ.get("DEVFLOW_TRAIN_CULPRIT_MODE", "").strip()
        self.culprit_mode = mode if mode in ("log", "on") else "off"
        levels = os.environ.get("DEVFLOW_TRAIN_CULPRIT_ON_CONFIDENCE", "").strip() or "high"
        self.culprit_on_confidence = frozenset(
            level.strip() for level in levels.split(",")
        ) & {"high", "medium", "low"}
        self.high_globs = tuple(high_globs or ())
        self.signatures: list = []
        self.codeowners = ""  # CODEOWNERS text on dev
        for key, value in overrides.items():
            setattr(self, key, value)


def bot_login(login: str) -> str:
    """GraphQL says 'name', REST says 'name[bot]'; compare without the suffix."""
    return (login or "").removesuffix("[bot]")


def parse_high_globs(text: str | None) -> list:
    """high_globs from the autopilot policy (JSON, a YAML subset); [] if absent."""
    if text is None:
        return []
    globs = json.loads(text).get("high_globs", [])
    if not isinstance(globs, list) or not all(isinstance(g, str) for g in globs):
        raise ValueError(f"{POLICY_FILE}: high_globs is not a list of strings")
    return globs


# Globs as the autopilot policy defines them: * matches within one path
# segment; only ** as a whole segment spans zero or more directories.
def glob_to_regex(glob: str) -> re.Pattern:
    parts = glob.split("/")
    out = ""
    for i, part in enumerate(parts):
        last = i == len(parts) - 1
        if part == "**":
            out += ".*" if last else "(?:[^/]+/)*"
            continue
        seg = ""
        for ch in part:
            seg += "[^/]*" if ch == "*" else ("[^/]" if ch == "?" else re.escape(ch))
        out += seg if last else seg + "/"
    return re.compile(out + r"\Z")


def high_path(files: list, globs: tuple) -> str | None:
    compiled = [(g, glob_to_regex(g)) for g in globs]
    for path in files:
        for glob, rx in compiled:
            if rx.match(path):
                return f"{path} matches {glob}"
    return None


# The same matcher as ci_scope.codeowners_regex (the light plan's code-owned
# rule), so the train and CI agree on which pull requests go alone; a test
# compares the two.
def codeowners_regex(pattern: str) -> re.Pattern:
    """GitHub's CODEOWNERS matching (gitignore rules without ! and [ ]).
    Case-sensitive, like GitHub."""
    anchored = "/" in pattern.rstrip("/")
    directory = pattern.endswith("/")
    body, out, i = pattern.strip("/"), [], 0
    while i < len(body):
        if body.startswith("**/", i):
            out.append("(?:.*/)?")
            i += 3
        elif body[i] == "*":
            out.append("[^/]*")
            i += 1
        else:
            out.append(re.escape(body[i]))
            i += 1
    tail = "/.*" if directory else "(?:/.*)?"
    return re.compile(("" if anchored else "(?:.*/)?") + "".join(out) + tail, re.DOTALL)


def code_owned(files: list, text: str) -> str | None:
    """The first path whose last matching CODEOWNERS line names owners."""
    rules = []
    for line in text.splitlines():
        if line.strip() and not line.lstrip().startswith("#"):
            pattern, *who = line.split()
            rules.append((codeowners_regex(pattern), who))
    for path in files:
        found = []
        for rx, who in rules:
            if rx.fullmatch(path):
                found = who
        if found:
            return path
    return None


def added_migrations(files: list) -> set:
    """(app, number, file name) of each migration file this change adds."""
    out = set()
    for f in files:
        match = MIGRATION.match(f["path"])
        if match and f.get("changeType") == "ADDED":
            out.add((match["app"], match["num"], f["path"].rsplit("/", 1)[1]))
    return out


# --- Reading a pull request -------------------------------------------------


def labels_of(node: dict) -> set:
    return {label["name"] for label in (node.get("labels") or {}).get("nodes", [])}


def by_actions_bot(item: dict) -> bool:
    """Written by GITHUB_TOKEN: a user may be called github-actions, a Bot may not."""
    author = item.get("author") or {}
    return (
        author.get("__typename") == "Bot"
        and bot_login(author.get("login")) == ACTIONS_LOGIN
    )


def assigned_reviewer(node: dict) -> str | None:
    """The login in the newest bot comment that carries the assignment marker."""
    for comment in reversed((node.get("comments") or {}).get("nodes", [])):
        if not by_actions_bot(comment):
            continue
        match = ASSIGN_MARKER.search(comment.get("body") or "")
        if match:
            pairs = dict(p.split("=", 1) for p in match.group(1).split() if "=" in p)
            if pairs.get("login"):
                return pairs["login"]
    return None


def latest_verdict(
    reviews: list,
    author: str,
    assigned: str | None = None,
    permissions: dict | None = None,
) -> dict | None:
    """The verdict of the newest devflow-review/v1 review posted by someone with
    write access who is not the author. The assigned reviewer's newest review
    wins when there is one: a later review by someone else does not replace
    it. A malformed newest review means no verdict; an older one never stands
    in for it.

    `permissions` maps a lower-case login to its repository permission
    (GitHub.attach_reviewer_permissions). The review's authorAssociation is
    not used: GitHub shows an org member with private membership as
    CONTRIBUTOR to the bot token."""
    permissions = permissions or {}
    trusted = [
        r
        for r in reviews
        if VERDICT_MARKER in (r.get("body") or "")
        and permissions.get(lower_login(r)) in WRITE
        and lower_login(r) != author.lower()
        # A dismissed review, or one another login edited, is no verdict.
        and r.get("state") != "DISMISSED"
        and bot_login((r.get("editor") or {}).get("login") or lower_login(r)).lower()
        == lower_login(r)
    ]
    trusted.sort(key=lambda r: r.get("submittedAt") or "")
    own = [r for r in trusted if assigned and lower_login(r) == assigned.lower()]
    newest = (own or trusted)[-1:]
    return parse_verdict(newest[0].get("body") or "") if newest else None


def lower_login(item: dict) -> str:
    return bot_login((item.get("author") or {}).get("login")).lower()


def parse_verdict(body: str) -> dict | None:
    """The verdict JSON of one review body (tier contract v2.1 parsing): the
    body must hold exactly one ```json fence, or a fake verdict fenced inside
    a finding's text could be read first. The block comes after the marker."""
    if body.count("```json") != 1:
        return None
    match = JSON_BLOCK.search(body)
    marker = body.find(VERDICT_MARKER)
    if not match or marker < 0 or match.start() < marker:
        return None
    try:
        verdict = json.loads(match.group(1))
    except ValueError:
        return None
    if isinstance(verdict, dict) and verdict.get("schema") == "devflow-review/v1":
        return verdict
    return None


def tier_rank(tier) -> int:
    return TIERS.index(tier) if isinstance(tier, str) and tier in TIERS else 2


def final_tier(verdict: dict, tight: bool = False) -> str:
    """The ordinal max of the reviewer's tier and the diff-only tier_check (a
    missing one, or one whose input is not "diff-only", is high). Low that
    asks for a person, or tight mode, is at least medium. The deterministic
    path scan is high_path and code_owned."""
    check = verdict.get("tier_check")
    diff_only = isinstance(check, dict) and check.get("input") == "diff-only"
    ranks = [
        tier_rank(verdict.get("tier")),
        tier_rank(check.get("tier") if diff_only else None),
    ]
    if verdict.get("needs_person") is not False or tight:
        ranks.append(1)
    return TIERS[max(ranks)]


def human_approvers(reviews: list, head: str, author: str) -> set:
    """Logins, lower case, that approved this head and are neither a bot nor the author."""
    return {
        lower_login(r)
        for r in reviews
        if r.get("state") == "APPROVED"
        and (r.get("commit") or {}).get("oid") == head
        and (r.get("author") or {}).get("__typename") != "Bot"
        and not ((r.get("author") or {}).get("login") or "").endswith("[bot]")
        and lower_login(r) not in ("", author.lower())
    }


def approvals_on_head(reviews: list, head: str, author: str) -> dict:
    """Who approved this head and when, last time each: people (not the
    author, never a bot) as their lower-case login, bots as "bot:<login>"."""
    people = human_approvers(reviews, head, author)
    out: dict = {}
    for r in reviews:
        who = r.get("author") or {}
        if r.get("state") != "APPROVED" or (r.get("commit") or {}).get("oid") != head:
            continue
        if who.get("__typename") == "Bot":
            key = "bot:" + bot_login(who.get("login")).lower()
        elif lower_login(r) in people:
            key = lower_login(r)
        else:
            continue
        out[key] = max(out.get(key, ""), r.get("submittedAt") or "")
    return out


def base_head(run: dict, repo: str) -> bool:
    head = (run.get("head_repository") or {}).get("full_name")
    return bool(head and head.lower() == repo.lower())


def own_head(node: dict) -> str | None:
    """A fork pull request's own head repository (lowercase); None for a
    base-repository head or a fork whose repository is gone."""
    if not node.get("isCrossRepository"):
        return None
    head = (node.get("headRepository") or {}).get("nameWithOwner")
    return head.lower() if head else None


def check_key(node: dict) -> str | tuple:
    """What a head's required runs are judged and cached by: its sha, and for
    a fork its own head repository too. A fork's own suites never count for
    another pull request on the same commit."""
    own = own_head(node)
    return (node["headRefOid"], own) if own else node["headRefOid"]


def run_for_pr(run: dict, repo: str, number: int | None) -> bool:
    # The run listing and its PR numbers are scoped to the base repository.
    # Without a PR number only a base-repository head counts.
    return base_head(run, repo) or (
        number is not None
        and any(pr.get("number") == number for pr in run.get("pull_requests") or [])
    )


def newest_run(contexts: list, req: dict) -> dict | None:
    """Newest non-skipped run in the head's verified base-repository suites."""
    runs = [
        c
        for c in contexts
        if c.get("__typename") == "CheckRun"
        and c.get("name") == req["context"]
        and ((c.get("checkSuite") or {}).get("app") or {}).get("databaseId")
        == req["app_id"]
        and c.get("conclusion") != "SKIPPED"
    ]
    # A queued re-run has no start time yet; it is the newest run.
    return max(runs, key=lambda c: c.get("startedAt") or "9999", default=None)


def check_states(contexts: list, required: list) -> dict:
    """State of each required check on the head: success, failure, pending or
    missing.

    Only runs from the required app count. Skipped runs are ignored and the
    newest other run decides, so a newer failure overrules an older success.
    """
    states = {}
    for req in required:
        newest = newest_run(contexts, req)
        if newest is None:
            states[req["context"]] = "missing"
        elif newest.get("status") != "COMPLETED":
            states[req["context"]] = "pending"
        elif newest.get("conclusion") != "SUCCESS":
            states[req["context"]] = "failure"
        else:
            states[req["context"]] = "success"
    return states


def checks_done_at(contexts: list, required: list) -> str:
    """When the last required check on the head finished, "" if unknown."""
    runs = [newest_run(contexts, req) for req in required]
    return max((r.get("completedAt") or "" for r in runs if r), default="")


def failed_at(contexts: list, required: list) -> str:
    """When the last failed required check on the head finished, "" if none."""
    runs = [newest_run(contexts, req) for req in required]
    return max(
        (
            r.get("completedAt") or ""
            for r in runs
            if r and r.get("status") == "COMPLETED" and r.get("conclusion") != "SUCCESS"
        ),
        default="",
    )


def by_train(comment: dict, train_login: str | None) -> bool:
    author = comment.get("author") or {}
    return (
        train_login is not None
        and author.get("__typename") == "Bot"
        and bot_login(author.get("login")) == train_login
    )


def marker(node: dict, pattern: re.Pattern, train_login: str | None) -> tuple:
    """(comment id, the groups after pr=) of the train's newest comment with
    this marker for this pull request, or (None, None)."""
    found = (None, None)
    for comment in (node.get("comments") or {}).get("nodes", []):
        if by_train(comment, train_login):
            for match in pattern.finditer(comment.get("body") or ""):
                if int(match.group(1)) == node["number"]:
                    found = (comment.get("databaseId"), match.groups()[1:])
    return found


def red_sha(node: dict, number: int, train_login: str | None = None) -> str | None:
    """The head on which the train last saw this pull request red alone. The
    train App posts the marker; older ones came from github-actions[bot]."""
    sha = None
    for comment in (node.get("comments") or {}).get("nodes", []):
        if not (by_actions_bot(comment) or by_train(comment, train_login)):
            continue
        for match in RED_MARKER.finditer(comment.get("body") or ""):
            if int(match.group(1)) == number:
                sha = match.group(2)
    return sha


def head_contexts(node: dict) -> list:
    """The head's runs of the required checks, attached by GitHub.attach_checks."""
    return node.get("_check_runs") or []


def head_rollup(node: dict) -> dict:
    """The head's statusCheckRollup: its id and state."""
    for commit in (node.get("commits") or {}).get("nodes", []):
        return (commit.get("commit") or {}).get("statusCheckRollup") or {}
    return {}


def current_head_rollup(node: dict) -> dict:
    """Only the rollup of headRefOid: checks are judged and cached by SHA."""
    for item in (node.get("commits") or {}).get("nodes", []):
        commit = item.get("commit") or {}
        if commit.get("oid") == node["headRefOid"]:
            return commit.get("statusCheckRollup") or {}
    return {}


def rollup_state(node: dict) -> str | None:
    """Every check, required or not, discounting verified foreign suites."""
    return node.get("_scoped_rollup_state", head_rollup(node).get("state"))


def scoped_rollup_state(state: str, contexts: list, trusted) -> str:
    """Discount a fork only if the complete contexts explain the aggregate.

    `trusted(suite id)` is False only for a verified suite of another head
    repository than the base or the judged pull request's own: a fork pull
    request's own red checks stay blockers. Status contexts and checks from
    unknown suites remain blockers: absence from the Actions listing does not
    prove a check is from a fork.
    """
    foreign, remaining = set(), set()
    for ctx in contexts:
        blockers = remaining
        if ctx.get("__typename") == "StatusContext":
            result = ctx.get("state")
            if result not in ("SUCCESS", "FAILURE", "ERROR", *ROLLUP_PENDING):
                return state
        elif ctx.get("__typename") == "CheckRun":
            if trusted((ctx.get("checkSuite") or {}).get("id")) is False:
                blockers = foreign
            if not ctx.get("status"):
                return state
            if ctx["status"] != "COMPLETED":
                result = "PENDING"
            elif ctx.get("conclusion") in ("SUCCESS", "SKIPPED", "NEUTRAL"):
                result = "SUCCESS"
            else:
                result = "FAILURE"
        else:
            return state
        if result != "SUCCESS":
            blockers.add("PENDING" if result in ROLLUP_PENDING else "FAILURE")
    severity = "PENDING" if state in ROLLUP_PENDING else "FAILURE"
    if severity not in foreign:
        return state
    if "FAILURE" in remaining:
        return "FAILURE"
    return "PENDING" if remaining else "SUCCESS"


def required_runs(runs: list, required: list) -> list | None:
    """Can the required runs from base-repository suites decide this head?

    None when only REST decides. The contexts hold each check suite's latest
    attempt only; REST also lists the older ones, and newest_run lets an
    older run decide in two cases: under a skipped latest run, and while a
    re-run has not yet created a required check (an aggregate job appears
    only once the jobs it needs finish). So a skipped or absent required
    check is read over REST."""
    wanted = {(r["context"], r["app_id"]) for r in required}
    if any(r.get("conclusion") == "SKIPPED" for r in runs):
        return None
    if wanted - {(r["name"], r["checkSuite"]["app"]["databaseId"]) for r in runs}:
        return None
    return runs


def solo_sends(node: dict, train_login: str | None) -> int:
    """How many times the train sent this head to the queue alone."""
    head, count = node.get("headRefOid"), 0
    for comment in (node.get("comments") or {}).get("nodes", []):
        if by_train(comment, train_login):
            count += sum(
                1 for found in SOLO_MARKER.finditer(comment.get("body") or "")
                if int(found.group(1)) == node["number"] and found.group(2) == head
            )
    return count


def last_queue_event(node: dict) -> tuple | None:
    events = [e for e in (node.get("timelineItems") or {}).get("nodes", [])
              if e.get("__typename") in ("AddedToMergeQueueEvent", "RemovedFromMergeQueueEvent")]
    if not events:
        return None
    e = events[-1]
    return (e["__typename"], e.get("reason"), e.get("createdAt"), (e.get("actor") or {}).get("__typename"))


# A head the train sent alone that left the queue without landing is sent
# again (solo_retry) at most SOLO_TRIES times in all, SOLO_RESEND_MINUTES
# after its removal. A queue red of its own checks gets train:red instead.
SOLO_TRIES = 3
SOLO_RESEND_MINUTES = 10
SOLO_SENT = "sent to the queue alone on this head; a person takes it from here"
SOLO_RED_PENDING = "sent alone, removed red from the queue: its queue logs decide"
SOLO_RED_UNREAD = "sent alone, removed red from the queue; its queue runs were not found: a person decides"


def solo_retry(m: dict, now: float | None = None) -> tuple | None:
    """("resend" | "wait" | "classify", why) for a head the train sent alone
    that is out of the queue, not merged and has auto-merge off; None when
    it stays with a person. A wipe (an entry with no removal, 8 Dec 2026),
    a removal by anyone, a conflict or a timeout: sent again. A failed-checks
    removal: classify its merge-group logs first (tick, solo_red)."""
    if m["solo_sha"] != m["head_sha"] or m["in_queue"] or m["auto_merge"]:
        return None
    if m["solo_sends"] >= SOLO_TRIES:
        return None
    last = m.get("queue_last")
    if last is None:
        return None
    kind, reason, at, _ = last
    if kind == "AddedToMergeQueueEvent":
        return ("resend", "it left the queue with no removal event (the queue was wiped)")
    since = iso_seconds(at)
    if since is not None and (now or time.time()) - since < SOLO_RESEND_MINUTES * 60:
        return ("wait", f"removed from the queue ({reason}): sent again {SOLO_RESEND_MINUTES} min after")
    if removal_kind(reason) == "red":
        return ("classify", reason)
    return ("resend", f"removed from the queue ({reason})")


def member_view(node: dict, required: list, train_login: str | None = None) -> dict:
    """The fields the train judges, from one GraphQL pull request node."""
    head = node["headRefOid"]
    files = (node.get("files") or {}).get("nodes", [])
    reviews = (node.get("reviews") or {}).get("nodes", [])
    author = bot_login((node.get("author") or {}).get("login"))
    approvals = approvals_on_head(reviews, head, author)
    migrations = added_migrations(files)
    conflict_comment, conflict = marker(node, CONFLICT_MARKER, train_login)
    _, solo = marker(node, SOLO_MARKER, train_login)
    _, clash = marker(node, CLASH_MARKER, train_login)
    _, adopted = marker(node, ADOPT_MARKER, train_login)
    _, suspect = marker(node, SUSPECT_MARKER, train_login)
    return {
        "number": node["number"],
        "id": node.get("id"),
        "title": node.get("title") or "",
        "author": author,
        "head_sha": head,
        "branch": node.get("headRefName") or "",
        "base": node.get("baseRefName"),
        "draft": bool(node.get("isDraft")),
        "fork": bool(node.get("isCrossRepository")),
        "labels": labels_of(node),
        "mergeable": node.get("mergeable"),
        "auto_merge": node.get("autoMergeRequest") is not None,
        "in_queue": bool(node.get("isInMergeQueue")),
        "review_decision": node.get("reviewDecision"),
        # Login -> when it approved this head; a bot as "bot:<login>".
        "approvals": approvals,
        "human_approvers": {k for k in approvals if not k.startswith("bot:")},
        # Reviewer and approver -> repository permission, from
        # GitHub.attach_reviewer_permissions and attach_permissions.
        "permissions": node.get("_permissions") or {},
        "verdict": latest_verdict(
            reviews, author, assigned_reviewer(node), node.get("_permissions") or {}
        ),
        "checks": check_states(head_contexts(node), required),
        # attach_checks read them (needs_checks); else they read as missing.
        "checks_read": "_check_runs" in node,
        "checks_done_at": checks_done_at(head_contexts(node), required),
        "rollup_state": rollup_state(node),
        # Both sides of a rename (GitHub.attach_rename_sources).
        "files": [f["path"] for f in files] + list(node.get("_previous_paths") or []),
        "files_complete": len(files) >= (node.get("changedFiles") or 0),
        "additions": int(node.get("additions") or 0),
        "deletions": int(node.get("deletions") or 0),
        "changed_files": int(node.get("changedFiles") or len(files)),
        "created_at": node.get("createdAt") or "",
        "migrations": migrations,
        "migration_apps": {app for app, _, _ in migrations},
        "red_sha": red_sha(node, node["number"], train_login),
        # (member head, dev commit) of the last conflict while building a rollup.
        "conflict": tuple(conflict) if conflict else None,
        "conflict_comment": conflict_comment,
        "solo_sha": solo[0] if solo else None,
        "clash_sha": clash[0] if clash else None,
        # The head the train last took out of the merge queue (adoptable).
        "adopted_sha": adopted[0] if adopted else None,
        # Singleton split child closed on base-red: quarantined to solo on this head.
        "suspect_sha": suspect[0] if suspect else None,
        # The train's solo markers on this head (solo_retry bounds re-sends),
        # and the newest queue event: (type, reason, createdAt, actor type).
        "solo_sends": solo_sends(node, train_login),
        "queue_last": last_queue_event(node),
    }


class Alone(str):
    """An exclusion that lets the pull request go to the queue on its own:
    every rule that holds it passed, only the train cannot carry it."""


UNKNOWN_MERGE = "mergeability not known yet"


def exclusion(
    m: dict, cfg: Config, reserved: dict, dev_sha: str | None = None, adopt: bool = False
) -> str | None:
    """Why this candidate cannot ride a batch now, or None. An Alone reason
    sends it to the queue by itself; any other reason holds it. `dev_sha` is
    dev's tip, for train:conflict. `adopt`: judged for adoption out of the
    merge queue. GitHub stops working out mergeability for a queued pull
    request once dev moves, so UNKNOWN passes and only CONFLICTING holds;
    the merges API finds a real conflict when the rollup is built."""
    if m["number"] in reserved:
        return f"in rollup #{reserved[m['number']]}"
    if m["draft"]:
        return "draft"
    if m["base"] != BASE:
        return f"base is {m['base']}"
    for label in HOLD_LABELS:
        if label in m["labels"]:
            return f"{label}: a person decides"
    if RED_LABEL in m["labels"] and m["red_sha"] in (None, m["head_sha"]):
        return "red alone on this head"
    if CONFLICT_LABEL in m["labels"] and m["conflict"] == (m["head_sha"], dev_sha):
        return "conflicted in a rollup on this head and this dev: waits for either to move"
    if m["in_queue"] and not adopt:
        return "already in the merge queue"
    if m["auto_merge"]:
        return "auto-merge is on: GitHub lands it alone"
    if not approved(m, cfg):
        return (
            "no approval on this head by a person with write access who is not"
            " the author, nor by the approver App"
        )
    verdict = head_verdict(m)
    tier = final_tier(verdict, cfg.tight) if verdict else None
    if verdict and verdict.get("verdict") != "pass":
        return f"review verdict {verdict.get('verdict')}"
    if tier == "medium" and not writer_approved(m):
        return (
            "medium tier: waits for an approval on this head by a person"
            " with write access who is not the author"
        )
    if m["mergeable"] == "CONFLICTING":
        return "conflicts with dev"
    if m["mergeable"] != "MERGEABLE" and not (adopt and m["mergeable"] == "UNKNOWN"):
        return f"{UNKNOWN_MERGE} ({m['mergeable']})"
    # The only rules that cost API calls (see needs_checks).
    bad = {name: state for name, state in m["checks"].items() if state != "success"}
    if m["rollup_state"] != "SUCCESS":
        # A red check that is not required is still red.
        bad["all checks"] = m["rollup_state"] or "none"
    if bad:
        return CHECKS_NOT_GREEN + ", ".join(f"{k}={v}" for k, v in sorted(bad.items()))
    if m["solo_sha"] == m["head_sha"]:
        retry = solo_retry(m)
        if retry is None:
            return SOLO_SENT
        if retry[0] == "wait":
            return retry[1]
        if retry[0] == "classify":
            return SOLO_RED_PENDING
        # "resend": the rules below send it alone again (or let it ride).
    owned_by_release = next((f for f in m["files"] if f in RELEASE_PLEASE_FILES), None)
    if owned_by_release:
        return (
            f"edits {owned_by_release}, which release-please owns: drop the edit"
            f" (git checkout origin/dev -- {owned_by_release})"
        )
    if m["fork"]:
        return Alone("fork: goes alone")
    if m["title"].startswith('Revert "'):
        return Alone("revert: goes alone")
    if not m["files_complete"]:
        return Alone("too many files to classify: goes alone")
    hit = next(
        (
            f
            for f in m["files"]
            if devflow_approval.floor_path(f)
            and not (f in TRAIN_BATCHABLE_FLOOR_FILES and writer_approved(m))
        ),
        None,
    )
    hit = hit or high_path(m["files"], cfg.high_globs)
    if hit:
        return Alone(f"high-risk path ({hit}): goes alone")
    owned = code_owned(m["files"], cfg.codeowners)
    if owned:
        return Alone(f"code-owned path, goes alone ({owned})")
    if m.get("suspect_sha") == m["head_sha"]:
        return Alone("red in a split rollup before base-red: goes alone on this head")
    if tier == "high":
        return Alone("review tier high: goes alone")
    return None


def head_verdict(m: dict) -> dict | None:
    """The devflow verdict on this head, if any. None is no verdict: the
    approval alone admits the pull request."""
    verdict = m["verdict"]
    return verdict if verdict is not None and verdict.get("head") == m["head_sha"] else None


def app_approved(m: dict, cfg: Config) -> bool:
    return bool(cfg.approver) and "bot:" + cfg.approver in m["approvals"]


def writer_approved(m: dict) -> bool:
    return any(m["permissions"].get(login) in WRITE for login in m["human_approvers"])


def approved(m: dict, cfg: Config) -> bool:
    """GitHub counts it approved, and this head has an approval by a person
    with write access who is not the author, or by the approver App."""
    return m["review_decision"] == "APPROVED" and (writer_approved(m) or app_approved(m, cfg))


def ready_since(m: dict, cfg: Config) -> str:
    """When this head became ready: the later of its first approval that
    counts and its last required check, from GitHub, so a restart keeps it."""
    counted = [
        at
        for who, at in m["approvals"].items()
        if m["permissions"].get(who) in WRITE or who == "bot:" + (cfg.approver or "-")
    ]
    return max(min(counted, default=""), m["checks_done_at"] or "")


def waits_on_checks(m: dict, reason: str | None) -> bool:
    """Excluded only because checks are still running: a member inside a
    rollup waits for them. A failed or missing check is not."""
    bad = [state for state in m["checks"].values() if state != "success"]
    rollup = m["rollup_state"]
    return bool(
        reason
        and reason.startswith(CHECKS_NOT_GREEN)
        and all(state == "pending" for state in bad)
        and (rollup == "SUCCESS" or rollup in ROLLUP_PENDING)
        and (bad or rollup in ROLLUP_PENDING)
    )


def needs_checks(node: dict, required: list, cfg: Config, adopt: bool = False) -> bool:
    """Read checks only when other rules allow intake. A non-green aggregate
    can be cleared only by inspecting the contexts of this exact head."""
    if rollup_state(node) != "SUCCESS" and not current_head_rollup(node):
        return False
    m = member_view(node, required, cfg.train_login)
    m["rollup_state"] = "SUCCESS"
    m["checks"] = {r["context"]: "success" for r in required}
    if adopt and m["adopted_sha"] == m["head_sha"]:
        return False
    reason = exclusion(m, cfg, {}, adopt=adopt)
    return reason is None or (not adopt and (isinstance(reason, Alone) or reason == SOLO_RED_PENDING))


def adopt_conflicted(data: dict, number: int, head: str | None, dev_sha: str | None) -> bool:
    """A queued pull request whose merge into a rollup conflicted in this
    loop on this head and this dev. It stays in the queue with no label
    (Live.open_rollup) and is not tried again until either moves."""
    return (data.get("adopt_conflicts") or {}).get(number) == (head, dev_sha)


def adoptable(repo: dict) -> list:
    """[(pull request, position)] of the merge queue entries the train may
    take into a rollup, back of the queue first: QUEUED, neither jumped nor
    solo, and behind every entry GitHub builds or holds by one more build
    round (maximumEntriesToBuild), so nothing near the head is touched.
    With the build size unknown, none."""
    queue = repo.get("mergeQueue") or {}
    build = (queue.get("configuration") or {}).get("maximumEntriesToBuild")
    if not isinstance(build, int) or build < 1:
        return []
    entries = (queue.get("entries") or {}).get("nodes", [])
    busy = max((e.get("position") or 0 for e in entries if e.get("state") != "QUEUED"), default=0)
    floor = max(busy, build) + build
    out = [
        (e["pullRequest"]["number"], e["position"])
        for e in entries
        if e.get("state") == "QUEUED"
        and not e.get("jump")
        and not e.get("solo")
        and (e.get("position") or 0) > floor
    ]
    return sorted(out, key=lambda entry: -entry[1])


# --- Batching ----------------------------------------------------------------


def round_robin(members: list) -> list:
    """Oldest first within an author; authors take turns, oldest PR first."""
    by_author: dict = {}
    for m in sorted(members, key=lambda m: m["number"]):
        by_author.setdefault(m["author"], []).append(m)
    queues = sorted(by_author.values(), key=lambda q: q[0]["number"])
    out = []
    while queues:
        out.extend(q.pop(0) for q in queues)
        queues = [q for q in queues if q]
    return out


# The queue's build width when the rules API gives none: max_entries_to_build
# of dev's queue ruleset on 8 Dec 2026.
QUEUE_WIDTH_DEFAULT = 16


def queued_cap(cfg: Config, width: int | None = None) -> tuple:
    """(cap on all open rollups, where it comes from). An explicit
    DEVFLOW_TRAIN_MAX_QUEUED_ROLLUPS wins. Else max_rollups plus the queue's
    build width (maximumEntriesToBuild from the rules API), or plus
    QUEUE_WIDTH_DEFAULT when that is not read: every building slot can fill
    while the queue builds a full round of rollups."""
    if cfg.max_queued_rollups is not None:
        return cfg.max_queued_rollups, "DEVFLOW_TRAIN_MAX_QUEUED_ROLLUPS"
    if isinstance(width, int) and width > 0:
        return cfg.max_rollups + width, f"default: max_rollups {cfg.max_rollups} + queue build width {width}"
    return (
        cfg.max_rollups + QUEUE_WIDTH_DEFAULT,
        f"default: max_rollups {cfg.max_rollups} + {QUEUE_WIDTH_DEFAULT}"
        " (the queue build width was not read)",
    )


def train_slots(cfg: Config, building: int, queued: int = 0, cap: int | None = None) -> int:
    """New rollups this tick: building ones count against max_rollups, and
    every open one, queued or not, against the open-rollup cap (queued_cap)."""
    cap = queued_cap(cfg)[0] if cap is None else cap
    return max(0, min(cfg.max_rollups - building, cap - queued - building))


def slots_reason(cfg: Config, building: int, queued: int, cap: tuple) -> str:
    """Why train_slots is what it is: both limits with their numbers, and the
    one that binds when no slot is free."""
    by_rollups = cfg.max_rollups - building
    by_cap = cap[0] - queued - building
    text = (
        f"DEVFLOW_TRAIN_MAX_ROLLUPS {cfg.max_rollups} - {building} building = {by_rollups};"
        f" open-rollup cap {cap[0]} ({cap[1]}) - {queued} queued - {building} building = {by_cap}"
    )
    if min(by_rollups, by_cap) > 0:
        return text
    binding = (
        "the open-rollup cap" if by_cap < by_rollups else "DEVFLOW_TRAIN_MAX_ROLLUPS"
    )
    return f"no free slot, {binding} binds: {text}"


def is_cache_buster(path: str) -> bool:
    """True for paths that invalidate CI/DB/container caches (migrations,
    lockfiles, Docker/compose/bake files, CI/stack/deploy manifests)."""
    name = path.rsplit("/", 1)[-1]
    return (
        bool(MIGRATION_PATH.search(path))
        or name in CACHE_BUSTER_FILES
        or name.startswith(("Dockerfile", "docker-compose", "requirements"))
        or path.startswith(CACHE_BUSTER_PREFIXES)
    )


def pr_lane(m: dict) -> str:
    """Group pull requests by CI cost and cache profile: pure frontend,
    gateway, and collector PRs ride in their own fast path-disjoint lanes,
    cache-busters ride together, and backend/mixed PRs ride together."""
    files = m.get("files") or ()
    if any(is_cache_buster(p) for p in files):
        return "cache_buster"
    if files and all(p.startswith("frontend/") for p in files):
        return "frontend"
    if files and all(p.startswith("agentcc-gateway/") for p in files):
        return "gateway"
    if files and all(p.startswith("fi-collector/") for p in files):
        return "collector"
    return "backend"


def is_risky_member(m: dict, now: float | None = None) -> bool:
    """Stale (>24h old), large (>1000 LOC), or wide (>100 files) PRs have
    elevated drop and split rates; cap any batch holding one at <=3 members."""
    loc = (m.get("additions") or 0) + (m.get("deletions") or 0)
    if loc > LARGE_PR_LOC or (m.get("changed_files") or 0) > HEAVY_PR_FILES:
        return True
    if now is not None:
        created = iso_seconds(m.get("created_at") or "")
        if created is not None and now - created > STALE_AGE_SECONDS:
            return True
    return False


def _is_migration_member(m: dict) -> bool:
    if m.get("migration_apps"):
        return True
    return any(MIGRATION_PATH.search(p) for p in (m.get("files") or ()))


def _fill_batch(
    pool: list,
    max_batch: int,
    min_batch: int,
    risky_cap: int,
    taken_apps: set,
    taken_files: set,
    now: float | None,
    migration_cap: int | None = None,
) -> tuple[list, list]:
    """Fill one batch from `pool`, preferring file-disjoint members first,
    capping any batch containing a stale/large/wide PR at `risky_cap`, and
    keeping any batch containing a migration PR capped at `migration_cap`.

    Never overlaps `taken_apps` (migration apps) or `taken_files` (files
    claimed by earlier batches opened in this tick). Only falls back to
    intra-batch file overlap when needed to reach `min_batch`."""
    mig_cap = (
        max(min_batch, min(max_batch, MIGRATION_BATCH_CAP))
        if migration_cap is None
        else migration_cap
    )
    batch: list = []
    rest: list = []
    batch_apps: set = set()
    batch_files: set = set()
    has_risky = False
    has_migration = False
    for m in pool:
        mine_apps = m.get("migration_apps") or set()
        mine_files = set(m.get("files") or ())
        m_risky = is_risky_member(m, now)
        m_migration = _is_migration_member(m)
        eff_cap = max_batch
        if has_risky or m_risky:
            eff_cap = min(eff_cap, risky_cap)
        if has_migration or m_migration:
            eff_cap = min(eff_cap, mig_cap)
        if (
            len(batch) < eff_cap
            and not ((taken_apps | batch_apps) & mine_apps)
            and not ((taken_files | batch_files) & mine_files)
        ):
            batch.append(m)
            batch_apps |= mine_apps
            batch_files |= mine_files
            has_risky = has_risky or m_risky
            has_migration = has_migration or m_migration
        else:
            rest.append(m)
    if len(batch) < min_batch and rest:
        still: list = []
        for m in rest:
            mine_apps = m.get("migration_apps") or set()
            mine_files = set(m.get("files") or ())
            m_risky = is_risky_member(m, now)
            m_migration = _is_migration_member(m)
            eff_cap = max_batch
            if has_risky or m_risky:
                eff_cap = min(eff_cap, risky_cap)
            if has_migration or m_migration:
                eff_cap = min(eff_cap, mig_cap)
            if (
                len(batch) < min_batch
                and len(batch) < eff_cap
                and not ((taken_apps | batch_apps) & mine_apps)
                and not (taken_files & mine_files)
            ):
                batch.append(m)
                batch_apps |= mine_apps
                batch_files |= mine_files
                has_risky = has_risky or m_risky
                has_migration = has_migration or m_migration
            else:
                still.append(m)
        rest = still
    return batch, rest


def _pack_lane_batches(
    waiting: list,
    batches: list,
    limit: int,
    max_batch: int,
    min_batch: int,
    risky_cap: int,
    taken_apps: set,
    taken_files: set,
    now: float | None,
) -> list:
    """Pack homogeneous batches from `waiting` into `batches` up to `limit`,
    returning any unbatched remainder."""
    while waiting and len(batches) < limit:
        batch, rest = _fill_batch(
            waiting, max_batch, min_batch, risky_cap, taken_apps, taken_files, now
        )
        if len(batch) < min_batch:
            return batch + rest
        batches.append(batch)
        taken_apps |= {app for m in batch for app in (m.get("migration_apps") or ())}
        taken_files |= {p for m in batch for p in (m.get("files") or ())}
        waiting = rest
    return waiting


def plan_batches(
    eligible: list,
    slots: int,
    max_batch: int,
    min_batch: int = 1,
    overdue: frozenset = frozenset(),
    now: float | None = None,
    risky_batch_cap: int = RISKY_BATCH_CAP,
) -> list:
    """Fill each rollup in order up to `max_batch` before opening the next,
    as many as the free slots allow, keeping homogeneous lanes (`frontend`,
    `backend`, `cache_buster`) separate first, keeping concurrent batches
    migration-app-disjoint and file-disjoint, and capping batches with stale
    (>24h), large (>1000 LOC), or wide (>100 files) members at <=3.

    To avoid starvation when slots are tight or a lane has fewer than
    `min_batch` members and at least one is in `overdue`, overdue-containing
    homogeneous lanes pack first, slots are reserved for any unresolved
    overdue leftovers before non-overdue lanes consume the last slot(s), and
    cross-lane packing plus donor stealing remain available."""
    if slots <= 0 or not eligible:
        return []
    min_batch = max(1, min(min_batch, max_batch))
    risky_cap = max(min_batch, min(max_batch, risky_batch_cap))
    batches: list = []
    taken_apps: set = set()
    taken_files: set = set()

    # Preserve eligible priority order while grouping by lane.
    lane_order: list = []
    by_lane: dict = {}
    pos = {m["number"]: i for i, m in enumerate(eligible)}
    for m in eligible:
        lane = pr_lane(m)
        if lane not in by_lane:
            lane_order.append(lane)
            by_lane[lane] = []
        by_lane[lane].append(m)

    overdue_lanes = [
        lane for lane in lane_order if any(m["number"] in overdue for m in by_lane[lane])
    ]
    fresh_lanes = [lane for lane in lane_order if lane not in overdue_lanes]

    # Phase 1: Pack homogeneous batches from lanes holding an overdue PR first.
    overdue_leftovers: list = []
    for lane in overdue_lanes:
        overdue_leftovers.extend(
            _pack_lane_batches(
                by_lane[lane],
                batches,
                slots,
                max_batch,
                min_batch,
                risky_cap,
                taken_apps,
                taken_files,
                now,
            )
        )

    # Phase 2: Pack non-overdue homogeneous lanes, holding back enough slot(s)
    # for any unresolved overdue leftovers so fresh lanes cannot starve them.
    unresolved_overdue = sum(1 for m in overdue_leftovers if m["number"] in overdue)
    reserve = (
        min(slots - len(batches), (unresolved_overdue + risky_cap - 1) // risky_cap)
        if unresolved_overdue
        else 0
    )
    fresh_limit = slots - reserve
    fresh_remaining: dict = {}
    for lane in fresh_lanes:
        rem = _pack_lane_batches(
            by_lane[lane],
            batches,
            fresh_limit,
            max_batch,
            min_batch,
            risky_cap,
            taken_apps,
            taken_files,
            now,
        )
        if rem:
            fresh_remaining[lane] = rem

    # Phase 3: Overdue starvation fallback: mix leftover lanes (overdue PRs
    # and their lane partners first, then held-back fresh items in priority
    # order) or borrow from a donor batch.
    overdue_lane_set = set(overdue_lanes)
    pool = sorted(
        overdue_leftovers + [m for lane in fresh_lanes for m in fresh_remaining.get(lane, ())],
        key=lambda m: (
            0 if m["number"] in overdue else 1 if pr_lane(m) in overdue_lane_set else 2,
            pos.get(m["number"], 0),
        ),
    )
    placed_from_pool: set = set()
    while pool and len(batches) < slots and any(m["number"] in overdue for m in pool):
        batch, rest = _fill_batch(
            pool, max_batch, min_batch, risky_cap, taken_apps, taken_files, now
        )
        if len(batch) < min_batch:
            need = min_batch - len(batch)
            late = any(m["number"] in overdue for m in batch)
            batch_lanes = {pr_lane(m) for m in batch}

            def _can_donate(candidate_batch: list, needed: int = need) -> bool:
                if len(candidate_batch) - needed < min_batch:
                    return False
                kept_part = candidate_batch[: len(candidate_batch) - needed]
                moved_part = candidate_batch[len(candidate_batch) - needed :]
                kept_files = {p for m in kept_part for p in (m.get("files") or ())}
                moved_files = {p for m in moved_part for p in (m.get("files") or ())}
                return not (kept_files & moved_files)

            donor_idx = next(
                (
                    i
                    for i in range(len(batches) - 1, -1, -1)
                    if _can_donate(batches[i])
                    and {pr_lane(m) for m in batches[i]} <= batch_lanes
                ),
                None,
            )
            if donor_idx is None:
                donor_idx = next(
                    (i for i in range(len(batches) - 1, -1, -1) if _can_donate(batches[i])),
                    None,
                )
            if not (batch and late and donor_idx is not None):
                break
            donor = batches[donor_idx]
            moved = donor[len(donor) - need :]
            batches[donor_idx] = donor[: len(donor) - need]
            batch = moved + batch
        batches.append(batch)
        placed_from_pool |= {m["number"] for m in batch}
        taken_apps |= {app for m in batch for app in (m.get("migration_apps") or ())}
        taken_files |= {p for m in batch for p in (m.get("files") or ())}
        pool = rest

    # Phase 4: If reserved slots went unused (e.g. an overdue PR could not
    # reach min_batch even across lanes), let remaining fresh lanes use them.
    if reserve and len(batches) < slots:
        for lane in fresh_lanes:
            rem = [m for m in fresh_remaining.get(lane, ()) if m["number"] not in placed_from_pool]
            if rem:
                _pack_lane_batches(
                    rem,
                    batches,
                    slots,
                    max_batch,
                    min_batch,
                    risky_cap,
                    taken_apps,
                    taken_files,
                    now,
                )
    return batches


# --- The rollup manifest -----------------------------------------------------


def new_manifest(base_sha: str, members: list, parent: str | None = None, infra_tries: int = 0) -> dict:
    ident = (
        time.strftime("%Y%m%d%H%M%S", time.gmtime())
        + "-"
        + "-".join(str(m["number"]) for m in members)
    )
    return {
        "schema": SCHEMA,
        "id": ident,
        "base_sha": base_sha,
        "head_sha": None,
        "parent": parent,
        # One re-run of the failed jobs of a red head, one re-enqueue after a
        # queue red; then the rollup splits.
        "retries": 0,
        "requeues": 0,
        # Infra retries and requeues its split ancestors spent (on_red): a
        # deterministic infra red (a hanging test that times out) is not
        # tried INFRA_TRIES times again at every bisection level.
        "infra_tries": infra_tries,
        "removals_seen": 0,
        # createdAt of the newest queue removal the train acted on: a count
        # of removals stalls once timelineItems(last: 20) is full.
        "removal_seen_at": "",
        "members": [
            {
                "pr": m["number"],
                "head_sha": m["head_sha"],
                "branch": m["branch"],
                "title": m["title"],
            }
            for m in members
        ],
    }


def rollup_title(manifest: dict) -> str:
    return "chore(train): land " + ", ".join(f"#{m['pr']}" for m in manifest["members"])


def render_manifest(manifest: dict) -> str:
    lines = [
        "Batch train rollup. The merge queue tests these pull requests together and lands them in one entry.",
        "Each member head is merged in order with no other change; each member is marked merged when this lands.",
        "",
    ]
    lines += [
        f"- #{m['pr']} at `{m['head_sha'][:12]}`: {m['title']}"
        for m in manifest["members"]
    ]
    if manifest.get("passed_on_retry"):
        lines += [
            "",
            (
                "Passed on retry: its failed jobs passed when re-run on the same head"
                f" (first red read as {manifest['passed_on_retry']})."
            ),
        ]
    if manifest.get("nonrequired_red"):
        lines += [
            "",
            "Enqueued with a red check that is not required (re-run once, still red):"
            f" {manifest['nonrequired_red']}.",
        ]
    lines += [
        "",
        "Docs: none (batch train rollup; each member pull request declares its own docs)",
    ]
    lines += [
        "",
        MANIFEST_MARKER,
        "```json",
        json.dumps(manifest, indent=1, sort_keys=True),
        "```",
    ]
    return "\n".join(lines)


def parse_manifest(body: str) -> dict:
    if MANIFEST_MARKER not in (body or ""):
        raise ValueError("no train manifest marker")
    match = JSON_BLOCK.search(body.split(MANIFEST_MARKER, 1)[1])
    if not match:
        raise ValueError("no json block after the manifest marker")
    manifest = json.loads(match.group(1))
    if manifest.get("schema") != SCHEMA or not manifest.get("members"):
        raise ValueError("not a devflow-train/v1 manifest with members")
    return manifest


def merge_message(member: dict, owner: str) -> str:
    """The message GitHub writes for a merge commit, so release notes read the same."""
    subject = merge_chain.merge_subject(member["pr"], owner, member["branch"])
    return f"{subject}\n\n{member['title']}"


# --- Red rollups ---------------------------------------------------------------


# RemovedFromMergeQueueEvent.reason as the dev queue writes it: failed_checks,
# merge_conflict, manual, merged (read 27 Nov 2026).
RED_REASONS = ("failed_checks",)


def removal_kind(reason: str | None) -> str:
    """Why the queue removed an entry: conflict, red, or manual. An unknown
    reason is manual: a person decides, and no member is marked red."""
    text = (reason or "").lower()
    if "conflict" in text:
        return "conflict"
    if text in RED_REASONS:
        return "red"
    return "manual"


def parse_signatures(text: str | None) -> list:
    """[(name, class, regex)] from the shared file. Its regexes are POSIX ERE
    read by grep -Ei, so translate the bracket classes, ignore case, and match
    within one line. Only the train reads class "apt": its regexes may span
    lines (a download line, then the timeout's exit code)."""
    if text is None:
        return []
    out = []
    for entry in json.loads(text):
        regex = entry["regex"]
        for posix, python in POSIX_CLASSES.items():
            regex = regex.replace(posix, python)
        if re.search(r"\[:[a-z]+:\]", regex):
            raise ValueError(
                f"{SIGNATURES_FILE}: {entry['name']} uses an untranslated POSIX class"
            )
        flags = re.IGNORECASE | (re.DOTALL if entry["class"] == "apt" else re.MULTILINE)
        out.append((entry["name"], entry["class"], re.compile(regex, flags)))
    return out


# A job log opens each step with a group that echoes the step's script and
# env ("##[group]Run <first line>" ... "##[endgroup]"). That is the
# workflow's source, not what ran: a script that names a signature (e2e-ci's
# image prefetch lists "toomanyrequests") must not make a real failure look
# like infra. Other groups (checkout's fetch, a tool's own) are output: kept.
LOG_LINE_PREFIX = re.compile(r"^\ufeff?(?:\d{4}-\d\d-\d\dT\d\d:\d\d:\d\d(?:\.\d+)?Z )?")


def step_output(text: str) -> str:
    """A job log without the echoed step scripts."""
    out, echo = [], False
    for line in text.splitlines():
        body = LOG_LINE_PREFIX.sub("", line, count=1)
        if body.startswith("##[group]Run "):
            echo = True
        elif echo:
            echo = not body.startswith("##[endgroup]")
        else:
            out.append(line)
    return "\n".join(out)


def retry_failed(log: str) -> bool:
    """The job's in-job retry of its failed tests ran and did not pass."""
    return bool(TEST_RETRY.search(log)) and not PASSED_ON_RETRY.search(log)


def classify_failure(logs: list, signatures: list) -> str:
    """'test' if a failed job's full log shows its failed tests failed again
    on the in-job retry (retry_failed) and its tail matches no infra
    signature (a dead service fails the retry too): the same head repeats
    that red, whatever else failed (a derived job such as the terminal
    inventory goes red with the shard). Else 'infra' only if there are
    failed jobs and every one is infra: its last LOG_TAIL_LINES lines match
    rate_limit, or an infra class and no permanent entry (a 429 also matches
    the permanent 4xx rule, so rate_limit wins). Else 'red'."""
    tails = [
        {cls for _, cls, rx in signatures if rx.search("\n".join(log.splitlines()[-LOG_TAIL_LINES:]))}
        for log in logs
    ]
    if any(
        retry_failed(log) and not classes & (INFRA_CLASSES | {"rate_limit"})
        for log, classes in zip(logs, tails)
    ):
        return "test"
    if not logs:
        return "red"
    for classes in tails:
        if "rate_limit" in classes:
            continue
        if not (classes & INFRA_CLASSES) or "permanent" in classes:
            return "red"
    return "infra"


# Pages of 100 merge_group runs failed_runs reads back to find a pull
# request's queue runs: a solo's red is read SOLO_RESEND_MINUTES or more after
# its removal; the queue's newest 500 covered 4 h on 9 Dec 2026.
QUEUE_RUN_PAGES = 5
# Retries (own checks) or requeues (queue) of an infra red before on_red
# rebuilds the rollup instead.
INFRA_TRIES = 3
# Run conclusions a retry re-runs (Live.retry: rerun-failed-jobs re-runs the
# failed and the cancelled jobs). startup_failure ran nothing to re-run.
RETRYABLE_RUN = ("failure", "timed_out", "cancelled")


def on_red(manifest: dict, failure: str, signal: str = "checks") -> dict:
    """Try the same head once, then split; a red single member leaves.

    A queue red is enqueued again once (an entry ahead may have been the
    cause). A red of the rollup's own required checks re-runs its failed jobs
    once, infra or not (`failure` names the class for the record), unless
    `failure` is 'test': a test that failed its in-job retry too fails a
    re-run, so it splits or leaves at once. The
    halves are rollups of any size: the minimum batch is for new batches, and
    bisection must reach the red member, never send it to the queue."""
    members = manifest["members"]
    if failure == "infra":
        # Infra (every failed job matches an infra signature, or a run was
        # cancelled or timed out) says nothing about a member: try the head
        # again, then rebuild it on a new head with nothing blamed. Never a
        # split or a train:red on infra.
        # INFRA_TRIES in all for the rollup and its split ancestors.
        count = "requeues" if signal == "queue" else "retries"
        spent = manifest.get("infra_tries", 0) + manifest.get(count, 0)
        if spent < INFRA_TRIES:
            return {"action": "requeue"} if signal == "queue" else {"action": "retry", "failure": failure}
        if len(members) == 1:
            # Bounded: a person looks. train:hold, never train:red.
            return {"action": "park", "pr": members[0]["pr"],
                    "why": f"red on infra {INFRA_TRIES} times, counting the rollups it was split from"}
        # Bisection still ends: halves of any size, nothing blamed yet. Each
        # half keeps one infra try of its own: a runner flake on a green
        # member is retried, never parked at once (B7), and a deterministic
        # hang costs one retry per level, not INFRA_TRIES.
        return {"action": "split", "halves": halves(members), "infra_tries": min(spent, INFRA_TRIES - 1)}
    if signal == "queue" and manifest.get("requeues", 0) < 1:
        return {"action": "requeue"}
    if signal == "checks" and failure != "test" and manifest.get("retries", 0) < 1:
        return {"action": "retry", "failure": failure}
    if len(members) == 1:
        return {
            "action": "evict",
            "pr": members[0]["pr"],
            "sha": members[0]["head_sha"],
        }
    return {"action": "split", "halves": halves(members)}


def halves(members: list) -> list:
    mid = (len(members) + 1) // 2
    return [[m["pr"] for m in members[:mid]], [m["pr"] for m in members[mid:]]]


# A rollup with a required check missing and every workflow run on its head
# finished this long ago is rebuilt (GitHub.stalled_checks): the check will
# never come. Long enough for a run GitHub is slow to create.
STALL_MINUTES = 30


def stalled_candidate(rollup: dict) -> bool:
    """A required check is missing and none is still running: only then are
    the head's runs read (one call), to see whether any can still report."""
    states = set(rollup["checks"].values())
    return "missing" in states and "pending" not in states


def stalled(runs: list, now: float, since: float | None = None) -> str | None:
    """Why the head's missing required check never comes, or None: every run
    on the head finished, and over STALL_MINUTES passed since the last
    required check finished (`since`) or a run ended startup_failure (it
    makes no check run). With neither, since the head's first run started
    (about its push). Not by every run's time: an edit to the rollup body
    (ask_approval, every 30 min) starts runs of other workflows, so the
    newest run never ages past STALL_MINUTES. No run at all is not stalled:
    GitHub may not have created them yet."""
    if not runs or any(r.get("status") != "completed" for r in runs):
        return None
    starts = [iso_seconds(r.get("updated_at")) or 0 for r in runs if r.get("conclusion") == "startup_failure"]
    # A run with no created_at reads as now: never stalled on a missing time.
    done = max([since or 0, *starts]) or min(iso_seconds(r.get("created_at")) or now for r in runs)
    if now - done < STALL_MINUTES * 60:
        return None
    names = sorted({str(r.get("name")) for r in runs if r.get("conclusion") == "startup_failure"})
    return (
        f"a required check never reported ({', '.join(names) or 'no run made it'} "
        f"{'ended startup_failure' if names else ''}); every run on the head ended {STALL_MINUTES}+ min ago"
    )


def new_removal(rollup: dict) -> bool:
    """A queue removal the train has not acted on. By the newest removal's
    time when the manifest records one: the count of removals is read from
    timelineItems(last: 20), so once a rollup has 20 queue events (a wipe
    adds an entry with no removal) a new removal pushes an old one out and
    the count stays flat. A manifest from before this field, or a removal
    with no time, compares counts."""
    manifest, at = rollup["manifest"], rollup.get("last_removal_at")
    if "removal_seen_at" in manifest and at:
        return at > (manifest.get("removal_seen_at") or "")
    return rollup["removals"] > manifest.get("removals_seen", 0)


def red_signal(rollup: dict, now: float | None = None) -> str | None:
    """Where a rollup went red: 'queue' (removed), 'checks' (a required check
    of its own PR run) or None. A red check that is not required blames no
    member: the rollup waits (rollup_action).

    A required red counts once every required check has finished, so one
    re-run covers every failed job. After the re-run it counts only if it
    finished after `retried_at`: a required check is an aggregate job that
    GitHub creates again only when the re-run jobs it needs finish (about
    30 min), and until then its newest run is the old failure. Past
    RETRY_WAIT_SECONDS the old failure counts: the re-run never came."""
    if rollup["in_queue"]:
        return None
    manifest = rollup["manifest"]
    if new_removal(rollup):
        if removal_kind(rollup["last_removal_reason"]) == "red":
            return "queue"
        return None
    states = set(rollup["checks"].values())
    # A missing check that can never come (stalled) does not hold a red.
    waiting = {"pending"} if rollup.get("stalled") else {"pending", "missing"}
    if "failure" not in states or states & waiting:
        return None
    retried = iso_seconds(manifest.get("retried_at"))
    if (
        retried is not None
        and rollup["failed_at"] <= manifest["retried_at"]
        and (now or time.time()) - retried < RETRY_WAIT_SECONDS
    ):
        return None
    return "checks"


# --- Culprit prediction (DEVFLOW_TRAIN_CULPRIT_MODE=log) -----------------------

# Backend CI runs pytest in futureagi/: its test ids and traceback frames are
# relative to that directory, a pull request's files to the repository root.
BACKEND_ROOT = "futureagi/"
# pytest -ra's summary: "FAILED <file>::<test> - <why>", or ERROR for a
# fixture or collection error. A captured log line ("ERROR    logger:...")
# has more than one space after the word.
FAILED_LINE = re.compile(r"^(?:FAILED|ERROR) ([\w-][\w./-]*\.py)(?:::|\s|$)")
# A --tb=short frame: "<file>:<line>: in <function>". A file outside the
# checkout starts with "/" (site-packages) or "." (.venv).
FRAME_LINE = re.compile(r"^([\w-][\w./-]*\.py):\d+: ")
ANSI = re.compile(r"\x1b\[[0-9;]*m")
# How a member's changed file meets a failing test, weakest first: in its
# app, in its package, on a failing traceback, the test file itself.
MATCH_LEVELS = ("app", "package", "traceback", "test")
CONFIDENCE = {"test": "high", "traceback": "medium", "package": "medium", "app": "low"}


def failing_tests(logs: list) -> tuple:
    """(test files, other files on their tracebacks), as repository paths,
    of the tests that failed their in-job retry (retry_failed). Only what
    the retry printed counts, up to its group's end: a test that passed on
    retry is no suspect."""
    tests, frames = set(), set()
    for log in logs:
        if not retry_failed(log):
            continue
        start = list(TEST_RETRY.finditer(log))[-1].end()
        end = log.find("##[endgroup]", start)
        for line in log[start : end if end >= 0 else len(log)].splitlines():
            body = ANSI.sub("", LOG_LINE_PREFIX.sub("", line, count=1))
            found = FAILED_LINE.match(body)
            if found:
                tests.add(BACKEND_ROOT + found.group(1))
                continue
            found = FRAME_LINE.match(body)
            if found:
                frames.add(BACKEND_ROOT + found.group(1))
    return sorted(tests), sorted(frames - tests)


def test_scope(test: str) -> tuple:
    """(packages, app) of a failing test file. Its packages are its own
    directory and the source directory it mirrors (its path without the
    tests/ segment), each only if it is inside the app and not the app
    itself. Its app is the Django app: futureagi/<app>/, or two levels
    under ee/."""
    parts = test.split("/")
    app = "/".join(parts[: 3 if parts[1:2] == ["ee"] else 2]) + "/"
    own = "/".join(parts[:-1]) + "/"
    mirror = "/".join(p for p in parts[:-1] if p != "tests") + "/"
    return {d for d in (own, mirror) if d.startswith(app) and d != app}, app


def culprit_key(suspect: dict) -> tuple:
    level = suspect["level"]
    return (MATCH_LEVELS.index(level) + 1 if level else 0, suspect["hits"])


def rank_suspects(tests: list, frames: list, members: list) -> list:
    """Each member as {"pr", "level", "hits"}, the likeliest red member
    first (ties keep the rollup's order). `members` is [(pr, changed
    files)]. A member's level is its strongest match to a failing test:
    "test" (it changed the test file), "traceback" (a file on a failing
    traceback), "package" (a file in the test's packages, test_scope, that
    is not another test module: a helper, a conftest or the source), "app"
    (a file in its app), or None. `hits` counts the failing tests it
    matches at that level, and `per_test` holds its level (4 to 0) for each
    failing test."""
    frames = set(frames)
    scopes = [(test, *test_scope(test)) for test in tests]
    ranked = []
    for pr, files in members:
        files = set(files)
        support = {f for f in files if not f.rsplit("/", 1)[-1].startswith("test_")}
        levels = []
        for test, packages, app in scopes:
            if test in files:
                levels.append(4)
            elif files & frames:
                levels.append(3)
            elif any(f.startswith(d) for f in support for d in packages):
                levels.append(2)
            else:
                levels.append(1 if any(f.startswith(app) for f in files) else 0)
        best = max(levels, default=0)
        ranked.append(
            {
                "pr": pr,
                "level": MATCH_LEVELS[best - 1] if best else None,
                "hits": levels.count(best) if best else 0,
                "per_test": levels,
            }
        )
    return sorted(ranked, key=culprit_key, reverse=True)


def predict_culprit(rollup: dict, members: dict, logs: list) -> dict | None:
    """The prediction a red rollup's halves carry, or None when no test
    failed its in-job retry. It names a member only when one ranks above
    every other (rank_suspects). Confidence: "high" when that member alone
    changed a failing test file and no other member matches above the app
    level, "medium" for a traceback or package match (or a shared one),
    "low" for an app match, when another member matches some failing test
    better than it does (two tests, two suspects: rollup 7225 on 7 Dec), or
    when another member's file list was cut at GitHub's 100
    (files_complete), "none" when it names nobody."""
    tests, frames = failing_tests(logs)
    if not tests:
        return None
    pairs = [
        (m["pr"], (members.get(m["pr"]) or {}).get("files") or [])
        for m in rollup["manifest"]["members"]
    ]
    ranked = rank_suspects(tests, frames, pairs)
    top = ranked[0]
    named = top["level"] is not None and (
        len(ranked) == 1 or culprit_key(ranked[1]) < culprit_key(top)
    )
    confidence = CONFIDENCE[top["level"]] if named else "none"
    if confidence == "high" and any(r["level"] not in (None, "app") for r in ranked[1:]):
        confidence = "medium"
    beaten = any(
        other["per_test"][i] > level for other in ranked[1:] for i, level in enumerate(top["per_test"])
    )
    cut = {pr for pr, _ in pairs if not (members.get(pr) or {}).get("files_complete")}
    if named and (beaten or cut - {top["pr"]}):
        confidence = "low"
    return {
        "origin": rollup["manifest"]["id"],
        "rollup": rollup["number"],
        "predicted": top["pr"] if named else None,
        "confidence": confidence,
        "ranked": [[r["pr"], r["level"], r["hits"]] for r in ranked],
        "tests": tests[:5],
    }


CULPRIT_ORIGIN = re.compile(r"[\w.-]+")


def carried_culprit(manifest: dict) -> dict | None:
    """The prediction a rollup's manifest carries, if it has the shape
    culprit_step writes; a body edited by hand carries none."""
    record = manifest.get("culprit")
    if not isinstance(record, dict):
        return None
    predicted = record.get("predicted")
    if (
        not isinstance(record.get("origin"), str)
        or not CULPRIT_ORIGIN.fullmatch(record["origin"])
        or not (predicted is None or type(predicted) is int)
        or record.get("confidence") not in ("high", "medium", "low", "none")
        or type(record.get("rollup")) is not int
    ):
        return None
    return record


def named(record: dict) -> str:
    return "nobody" if record["predicted"] is None else f"#{record['predicted']}"


def culprit_first(halves: list, record: dict, cfg: Config) -> list | None:
    """On mode: the split that tests the predicted member alone, the rest
    together, when the prediction's confidence is allowed; else None."""
    pr = record["predicted"]
    if cfg.culprit_mode != "on" or pr is None or record["confidence"] not in cfg.culprit_on_confidence:
        return None
    members = [m for half in halves for m in half]
    if pr not in members:
        return None
    return [[pr], [m for m in members if m != pr]]


def culprit_step(result: dict, failures: dict, red_jobs: dict, reader, live, cfg: Config) -> dict:
    """After plan(), in log or on mode: rollup number -> what this tick
    predicts or learns. A rollup that splits on a test red of its own
    checks gets a prediction (predict_culprit): a queue red may be an entry
    ahead's. A splitting rollup that already carries one passes it on, so
    only the first red of a lineage predicts. Its halves carry it
    (Live.open_rollup). In on mode an allowed prediction changes that first
    split to the member alone and the rest (culprit_first), applied only
    once every rollup's step went through; nothing else changes. A single
    member evicted on a test red of its own checks, from a rollup that
    carries one, gets the outcome marker (Live.evict): an infra or queue
    red is not the predicted test's. Nothing new is read: the failed jobs'
    logs are the ones the tick just read (GitHub.job_logs keeps them). An
    error only warns, and every split stays as plan() made it."""
    out, halves, outcomes, rewrites = {}, {}, {}, []
    try:
        for act in result["rollup_actions"]:
            rollup = result["_rollups"][act["rollup"]]
            number, record = rollup["number"], carried_culprit(rollup["manifest"])
            if act["action"] == "split" and record is not None:
                # Passed on as it is; "first" belongs to the split that did it.
                halves[rollup["manifest"]["id"]] = record
                out[number] = {k: v for k, v in record.items() if k != "first"}
            elif (
                act["action"] == "split"
                and failures.get(number) == "test"
                and act.get("signal") == "checks"
                and number in red_jobs
            ):
                record = predict_culprit(rollup, result["_members"], reader.job_logs(red_jobs[number]))
                if record is None:
                    continue
                first = culprit_first(act["halves"], record, cfg)
                print(
                    f"train culprit: rollup #{number} red on {record['tests']}:"
                    f" predicts {named(record)} ({record['confidence']}),"
                    f" ranked {record['ranked']}; {cfg.culprit_mode} mode: "
                    + (f"it tests {named(record)} alone first" if first else "it splits as before"),
                    flush=True,
                )
                if first:
                    record = {**record, "first": True}
                    rewrites.append((act, first))
                halves[rollup["manifest"]["id"]] = out[number] = record
            elif (
                act["action"] == "evict"
                and record
                and failures.get(number) == "test"
                and act.get("signal") == "checks"
            ):
                hit = record["predicted"] == act["pr"]
                outcomes[number] = out[number] = {**record, "actual": act["pr"], "hit": hit}
                verdict = "right" if hit else "wrong"
                print(
                    f"train culprit: rollup #{number} isolates #{act['pr']}; rollup"
                    f" #{record['rollup']} predicted {named(record)}"
                    f" ({record['confidence']}):"
                    f" {'named nobody' if record['predicted'] is None else verdict}",
                    flush=True,
                )
    except Exception as err:  # noqa: BLE001 - fail open: a prediction never stops a tick
        print(f"::warning title=train culprit::prediction skipped: {err!r}", flush=True)
        out, halves, outcomes, rewrites = {}, {}, {}, []
    for act, first in rewrites:
        act["halves"] = first
    if live:
        live.culprit_halves, live.culprit_outcomes = halves, outcomes
    return out


def culprit_marker(outcome: dict) -> str:
    return (
        f"<!-- devflow-train:culprit origin={outcome['origin']}"
        f" predicted={outcome['predicted'] or 'none'}"
        f" confidence={outcome['confidence']} actual={outcome['actual']} -->"
    )


def culprit_tally(rollups: list, comments: dict, train_login: str) -> dict:
    """Predictions against what bisection found. `rollups` are rollup pull
    request nodes (author, body); `comments` maps a member to its comment
    nodes. Only the train App's own writes count: anyone can comment. A
    prediction counts once, by its origin rollup, however many halves carry
    it. Right: the predicted member is one that bisection isolated (a split
    can isolate two). Wrong: it named another. Named nobody: it named no
    member, and bisection isolated one. Unresolved: nothing isolated yet
    (both halves passed, a rebuild, still running)."""
    train = bot_login(train_login)
    predictions: dict = {}
    for node in rollups:
        if not by_train(node, train):
            continue
        try:
            record = carried_culprit(parse_manifest(node.get("body") or ""))
        except ValueError:
            continue
        if record:
            predictions.setdefault(record["origin"], record)
    isolated: dict = {}
    for nodes in comments.values():
        for node in nodes:
            if not by_train(node, train):
                continue
            for origin, predicted, confidence, actual in CULPRIT_MARKER.findall(node.get("body") or ""):
                predictions.setdefault(
                    origin,
                    {
                        "origin": origin,
                        "predicted": None if predicted == "none" else int(predicted),
                        "confidence": confidence,
                    },
                )
                isolated.setdefault(origin, set()).add(int(actual))
    counts = {"right": 0, "wrong": 0, "named nobody": 0, "unresolved": 0}
    by_confidence: dict = {}
    wrong = []
    for origin, record in sorted(predictions.items()):
        found = isolated.get(origin)
        if not found:
            kind = "unresolved"
        elif record.get("predicted") is None:
            kind = "named nobody"
        elif record["predicted"] in found:
            kind = "right"
        else:
            kind = "wrong"
            wrong.append(
                {
                    "origin": origin,
                    "rollup": record.get("rollup"),
                    "predicted": record["predicted"],
                    "isolated": sorted(found),
                }
            )
        counts[kind] += 1
        tier = by_confidence.setdefault(record.get("confidence") or "none", dict.fromkeys(counts, 0))
        tier[kind] += 1
    resolved = counts["right"] + counts["wrong"] + counts["named nobody"]
    share = round(counts["right"] / resolved, 3) if resolved else None
    return {
        "predictions": len(predictions),
        **counts,
        "resolved": resolved,
        "share_right": share,
        "by_confidence": by_confidence,
        "wrong_calls": wrong,
        # The design's gate for building "on": the rule names the member
        # that bisection isolates in 80% or more of red rollups, with no
        # wrong call.
        "gate_met": bool(resolved) and share >= 0.8 and not counts["wrong"],
    }


def culprit_report(reader, train_login: str, days: float, now: float | None = None) -> dict:
    """culprit_tally over the rollups opened in the last `days` days: their
    manifests (one search), then the comments of the member of each closed,
    unmerged single-member rollup that carries a prediction (bisection's
    leaves, PAGE_SIZE a query)."""
    since = time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime((now or time.time()) - days * 86400))
    owner, name = reader.repo.split("/")
    query = (
        "query($q: String!, $after: String) { search(query: $q, type: ISSUE, first: 100, after: $after) "
        + PAGE.format("... on PullRequest { number state merged body author { __typename login } }")
        + " }"
    )
    rollups = reader.pages(
        query,
        lambda d: d["search"],
        q=f'repo:{reader.repo} is:pr label:"{ROLLUP_LABEL}" created:>={since}',
    )
    leaves = set()
    for node in rollups:
        if not by_train(node, bot_login(train_login)):
            continue
        if node.get("state") != "CLOSED" or node.get("merged"):
            continue
        try:
            manifest = parse_manifest(node.get("body") or "")
        except ValueError:
            continue
        pr = manifest["members"][0].get("pr")
        if carried_culprit(manifest) and len(manifest["members"]) == 1 and type(pr) is int:
            leaves.add(pr)
    comments: dict = {}
    leaves = sorted(leaves)
    for i in range(0, len(leaves), PAGE_SIZE):
        fields = " ".join(
            f"pr{n}: pullRequest(number: {n}) {{ number comments(last: 100) {{ nodes {{ body author {{ __typename login }} }} }} }}"
            for n in leaves[i : i + PAGE_SIZE]
        )
        out = reader.graphql(REPO_VARS.format("", fields), owner=owner, name=name)
        for node in (out.get("repository") or {}).values():
            if node:
                comments[node["number"]] = (node.get("comments") or {}).get("nodes") or []
    return {
        "since": since,
        "rollups_read": len(rollups),
        "members_read": len(comments),
        **culprit_tally(rollups, comments, train_login),
    }


# The train's close comments (execute): a split of a red of the rollup's own
# checks, and a single member that leaves red.
SPLIT_CLOSE = "Closed by the batch train: red (checks), split into "
EVICT_CLOSE = re.compile(r"Closed by the batch train: #(\d+) is red on its own\.")


def backtest_verdict(record: dict | None, isolated: set, landed: set) -> str:
    """right, wrong, named nobody or unresolved, from the train's own
    record below the split: `isolated` members left alone on a test red,
    `landed` members whose same head merged later. Wrong needs proof that
    the predicted member was green: another member isolated red does not
    clear it (two can be red)."""
    if record is None:
        return "unresolved"
    predicted = record["predicted"]
    if predicted is None:
        return "named nobody" if isolated else "unresolved"
    if predicted in isolated:
        return "right"
    return "wrong" if predicted in landed else "unresolved"


def culprit_backtest(reader, train_login: str, since: str, required: list, signatures: list,
                     budget: int = 600) -> dict:
    """culprit_step's rule over history: each rollup created since `since`
    that the train split on a red of its own checks, the first split of its
    lineage. The inputs are rebuilt: the red run's kept job logs (the same
    failing_tests and classify_failure) and the members' changed files
    (GraphQL now, the same 100-file cap). The truth is the train's own
    record (manifest parents, its close comments): a member that left alone
    ("is red on its own") on a test red below the split was red; a member
    whose same head landed in a later merged rollup was green. REST reads
    stop at `budget`."""
    owner, name = reader.repo.split("/")
    query = (
        "query($q: String!, $after: String) { search(query: $q, type: ISSUE, first: 100, after: $after) "
        + PAGE.format(
            "... on PullRequest { number state merged createdAt body author { __typename login } "
            "comments(last: 10) { nodes { body author { __typename login } } } }"
        )
        + " }"
    )
    nodes = reader.pages(
        query, lambda d: d["search"], q=f'repo:{reader.repo} is:pr label:"{ROLLUP_LABEL}" created:>={since}'
    )
    train = bot_login(train_login)
    rollups, children = {}, {}
    for node in nodes:
        if not by_train(node, train):
            continue
        try:
            manifest = parse_manifest(node.get("body") or "")
        except ValueError:
            continue
        closes = [c.get("body") or "" for c in (node.get("comments") or {}).get("nodes") or [] if by_train(c, train)]
        rollups[manifest["id"]] = {"number": node["number"], "merged": bool(node.get("merged")),
                                   "manifest": manifest, "closed": "\n".join(closes)}
        if manifest.get("parent"):
            children.setdefault(manifest["parent"], []).append(manifest["id"])

    def split(rollup: dict) -> bool:
        return SPLIT_CLOSE in rollup["closed"] and len(rollup["manifest"]["members"]) > 1

    def below(ident: str) -> list:
        out = []
        for child in children.get(ident, []):
            out += [rollups[child], *below(child)]
        return out

    start = reader.calls

    class OverBudget(Exception):
        pass

    def red_logs(rollup: dict) -> list:
        if reader.calls - start >= budget:
            raise OverBudget
        runs = reader.failed_runs({"head_sha": rollup["manifest"]["head_sha"]}, "checks")
        try:
            jobs = reader.failed_jobs(runs, required)
        except RuntimeError:  # the jobs listing answers 502 now and then: once more
            jobs = reader.failed_jobs(runs, required)
        return reader.job_logs(jobs)

    def ancestors(rollup: dict) -> list:
        out, seen = [], set()
        parent = rollup["manifest"].get("parent")
        while parent in rollups and parent not in seen:
            seen.add(parent)
            out.append(parent)
            parent = rollups[parent]["manifest"].get("parent")
        return out

    def backtest_row(ident: str, rollup: dict) -> dict:
        logs = red_logs(rollup)
        row = {"class": classify_failure(logs, signatures)}
        if row["class"] != "test":
            return {**row, "verdict": "not a test red"}
        members = [m["pr"] for m in rollup["manifest"]["members"]]
        fields = " ".join(
            f"pr{n}: pullRequest(number: {n}) {{ number changedFiles files(first: 100) {{ nodes {{ path }} }} }}"
            for n in members
        )
        files = {}
        for node in (reader.graphql(REPO_VARS.format("", fields), owner=owner, name=name).get("repository") or {}).values():
            if node:
                paths = [f["path"] for f in (node.get("files") or {}).get("nodes") or []]
                files[node["number"]] = {"files": paths, "files_complete": len(paths) >= (node.get("changedFiles") or 0)}
        record = predict_culprit(rollup, files, logs)
        # Green: the same member head landed later in any merged rollup.
        landed = {
            m["pr"]
            for m in rollup["manifest"]["members"]
            if any(
                later["merged"]
                and later["number"] > rollup["number"]
                and (m["pr"], m["head_sha"]) in {(x["pr"], x["head_sha"]) for x in later["manifest"]["members"]}
                for later in rollups.values()
            )
        }
        isolated = set()
        for child in below(ident):
            left = EVICT_CLOSE.search(child["closed"])
            if left and classify_failure(red_logs(child), signatures) == "test":
                isolated.add(int(left.group(1)))
        return {
            **row,
            "tests": record["tests"] if record else [],
            "predicted": record["predicted"] if record else None,
            "confidence": record["confidence"] if record else "none",
            "ranked": record["ranked"] if record else [],
            "isolated": sorted(isolated),
            "landed": sorted(landed),
            "verdict": backtest_verdict(record, isolated, landed),
            # Weaker than a verdict: members that rode with the prediction's
            # rest landed green, and the predicted member did not land.
            "rest_landed": bool(
                record and record["predicted"] is not None
                and landed - {record["predicted"]} and record["predicted"] not in landed
            ),
        }

    rows, predicted_ids = [], set()
    for ident, rollup in sorted(rollups.items(), key=lambda kv: kv[1]["number"]):
        # As the live train: a split below one that predicted carries that
        # prediction; one below a split on another red predicts itself.
        if not split(rollup) or set(ancestors(rollup)) & predicted_ids:
            continue
        row = {"rollup": rollup["number"], "members": [m["pr"] for m in rollup["manifest"]["members"]]}
        rows.append(row)
        try:
            row.update(backtest_row(ident, rollup))
        except OverBudget:
            row["verdict"] = "skipped: REST budget"
        except WRITE_ERRORS as err:
            row["verdict"] = f"not read: {err}"[:200]
        if row.get("class") == "test":
            predicted_ids.add(ident)
    counted = [r for r in rows if r.get("verdict") in ("right", "wrong", "named nobody")]
    by_confidence: dict = {}
    for row in counted:
        tier = by_confidence.setdefault(row["confidence"], {"right": 0, "wrong": 0, "named nobody": 0})
        tier[row["verdict"]] += 1
    return {
        "since": since,
        "rollups_read": len(rollups),
        # GitHub's search stops at 1,000 results: an earlier --since is cut.
        "search_capped": len(nodes) >= 1000,
        "splits": len(rows),
        "rest_calls": reader.calls - start,
        "resolved": len(counted),
        **{v: sum(r.get("verdict") == v for r in rows) for v in ("right", "wrong", "named nobody", "unresolved")},
        "by_confidence": by_confidence,
        # A level may turn on with 80% or more of its named calls right and
        # no wrong call over its resolved sample (n is in by_confidence).
        "qualifying_levels": sorted(
            level
            for level, t in by_confidence.items()
            if level != "none" and t["right"] + t["wrong"]
            and t["right"] / (t["right"] + t["wrong"]) >= 0.8 and not t["wrong"]
        ),
        "rows": rows,
    }


def stale_members(
    manifest: dict,
    live: dict,
    cfg: Config,
    in_queue: bool = False,
    adoptable_prs: frozenset | set = frozenset(),
) -> list:
    """Members that moved since the rollup was built, or that no longer pass
    every admission rule (a red check, a lost approval or verdict, a hold
    label, enqueued alone). A member whose checks are only running, or whose
    mergeability GitHub has not worked out yet, waits.

    In the queue only a moved head, a lost approval or a hold label counts:
    landing then would ignore a withdrawn approval. A member's check state
    does not: the queue's run on the union decides.

    Pre-queue, auto-merge alone (without queue entry) does not drop a member
    already riding a rollup, and when adoption is active a member manually
    queued behind the active build round (`adoptable_prs`) stays in the rollup
    so execute() can dequeue its duplicate solo entry in place instead of
    rebuilding the whole batch. Hold labels stay immediate and fail-closed."""
    stale = []
    for member in manifest["members"]:
        m = live.get(member["pr"])
        if m is None or m["head_sha"] != member["head_sha"]:
            stale.append(member["pr"])
            continue
        if in_queue:
            if not approved(m, cfg) or m["labels"] & set(HOLD_LABELS):
                stale.append(member["pr"])
            continue
        adopt = bool(m["in_queue"] and m["number"] in adoptable_prs)
        check_m = {**m, "auto_merge": False} if (not m["in_queue"] or adopt) else m
        reason = exclusion(check_m, cfg, {}, adopt=adopt)
        if reason and not (waits_on_checks(m, reason) or reason.startswith(UNKNOWN_MERGE)):
            stale.append(member["pr"])
    return stale


# Workflow run conclusions that count as red.
RED_RUN = ("failure", "timed_out", "cancelled", "startup_failure")


def own_run(run: dict) -> bool:
    """A run of this workflow: the plan job a label on a rollup starts."""
    return os.path.basename((run.get("path") or "").split("@")[0]) == WORKFLOW_FILE


def red_outside_required(runs: list) -> dict:
    """The workflow runs on a rollup head whose required checks are green:
    the newest run of each workflow and event, the train's own aside.
    `failed` are red, `running` says one is not done, `own_red` says the
    train's own plan run is red."""
    newest: dict = {}
    for r in runs:
        key = (r.get("workflow_id"), r.get("event"))
        if key not in newest or (r.get("created_at") or "") > (newest[key].get("created_at") or ""):
            newest[key] = r
    rest = [r for r in newest.values() if not own_run(r)]
    return {
        "failed": [r for r in rest if r.get("conclusion") in RED_RUN],
        "running": any(r.get("status") != "completed" for r in rest),
        "own_red": any(r.get("conclusion") in RED_RUN for r in newest.values() if own_run(r)),
    }


def nonrequired_step(rollup: dict, red: dict | None) -> dict:
    """A rollup whose required checks are green while another check is not.

    Never stalls enqueue while a non-required workflow is still running: GitHub
    gates the merge queue only on required checks, and waiting exposed green
    rollups to stale-member drops and base-red closes. If a non-required check
    has already failed on this head, wait only when `red` has not been read yet;
    once read, return {"alert": ...} so execute posts one notice while still
    enqueueing immediately."""
    if rollup["rollup_state"] in ROLLUP_PENDING:
        return {}
    if red is None:
        return {"wait": "a check that is not required is not green: it blames no member"}
    if red["failed"]:
        return {"alert": ", ".join(red["checks"]) or "a check outside GitHub Actions"}
    if red["own_red"] or red["running"]:
        return {}
    return {"alert": ", ".join(red["checks"]) or "a check outside GitHub Actions"}


def rollup_approved(rollup: dict, live: dict) -> bool:
    """An approval on the rollup head by the approver App, or by a person
    with write access who authored none of its members."""
    authors = {
        live[m["pr"]]["author"].lower()
        for m in rollup["manifest"]["members"]
        if m["pr"] in live
    }
    return rollup["app_approved"] or bool(rollup["person_approvers"] - authors)


def rollup_action(
    rollup: dict,
    live: dict,
    failure: str | None,
    cfg: Config,
    paused: bool = False,
    dev_red: list | None = None,
    no_queue: bool = False,
    now: float | None = None,
    nonrequired: dict | None = None,
    dev_red_then: list | None = None,
    adoptable_prs: frozenset | set = frozenset(),
) -> dict:
    """What one tick does with one open rollup pull request.

    While the base is red (paused), a red rollup is closed, not split and
    not evicted: its red says nothing about its members, which re-batch
    once dev is fixed. `dev_red` is the rollup's failed (or held) jobs that
    dev's newest finished push run also fails: a red single member is held,
    not evicted, until dev passes them, and then its rollup is rebuilt.
    `now` is the tick's time in epoch seconds (default: now). `nonrequired`
    is its head's red that no required check explains (nonrequired_step).
    `dev_red_then` is its failed jobs that dev also failed when its red run
    started (GitHub.dev_red_jobs_at). With none of them red on dev now
    (`dev_red`), the red is the base's: the rollup is rebuilt on the new dev,
    nothing dropped, instead of a re-run (it repeats the same merge commit),
    a split or an eviction."""
    now = now or time.time()
    manifest = rollup["manifest"]
    if not rollup["chain_ok"] or rollup["head_sha"] != manifest.get("head_sha"):
        # A commit that is not a signed member merge: someone pushed to it.
        return {
            "action": "rebuild",
            "drop": [],
            "why": "rollup head is not the one the train built",
        }
    stale = stale_members(manifest, live, cfg, rollup["in_queue"], adoptable_prs)
    if stale:
        return {"action": "rebuild", "drop": stale}
    if rollup["in_queue"]:
        # GitHub could not merge it onto the entries ahead (a pull request
        # that entered after it was built): rebuild now, and the conflict
        # check keeps the clashing member out of the new rollup.
        since = rollup.get("unmergeable_since")
        if cfg.conflict_check != "off" and since is not None and now - since >= UNMERGEABLE_SECONDS:
            why = f"unmergeable in the merge queue for {int(now - since) // 60} min"
            if cfg.conflict_check == "on":
                return {"action": "rebuild", "drop": [], "why": why}
            return {"action": "wait", "why": f"would rebuild (conflict check in log mode): {why}"}
        if manifest.get("nonrequired_red"):
            return {
                "action": "wait",
                "why": f"in the queue with a red check that is not required: {manifest['nonrequired_red']}",
            }
        return {"action": "wait"}
    if new_removal(rollup):
        kind = removal_kind(rollup["last_removal_reason"])
        if kind == "conflict":
            return {"action": "rebuild", "drop": []}
        if kind == "manual" and rollup["last_removal_by_person"]:
            return {"action": "release"}
        if kind == "manual":
            return {
                "action": "rebuild",
                "drop": [],
                "why": f"the queue removed it ({rollup['last_removal_reason']}), not a person",
            }
    if rollup.get("stalled") and "failure" not in rollup["checks"].values():
        # A required check that can never come (a startup_failure run makes
        # no check run): red_signal would wait for it forever and the rollup
        # would hold its slot. A new head starts every workflow again. With
        # a red check too, that red is acted on below (red_signal).
        return {"action": "rebuild", "drop": [], "why": rollup["stalled"]}
    signal = red_signal(rollup, now)
    held = manifest.get("held")
    if paused and (signal or held):
        act: dict = {"action": "close-red", "signal": signal or "held"}
        if len(manifest["members"]) == 1 and manifest.get("parent") is not None:
            sole = manifest["members"][0]
            act["suspect"] = {"pr": sole["pr"], "sha": sole["head_sha"]}
        return act
    if held:
        # Never ensure: auto-merge stays as the red left it.
        if dev_red:
            return {"action": "hold", "jobs": held}
        return {"action": "rebuild", "drop": [], "why": "dev passes the held jobs"}
    if signal:
        act = on_red(manifest, failure or "red", signal)
        if act["action"] == "evict" and dev_red:
            return {"action": "hold", "signal": signal, "jobs": dev_red, "new": True}
        if dev_red_then and not dev_red and act["action"] in ("retry", "split", "evict"):
            names = ", ".join(sorted({j["job"] for j in dev_red_then}))
            return {
                "action": "rebuild",
                "drop": [],
                "signal": signal,
                "why": f"red on {names}, which dev also failed when it ran; dev passes it now",
            }
        act["signal"] = signal
        return act
    required_green = all(v == "success" for v in rollup["checks"].values())
    step = {}
    if required_green and rollup["rollup_state"] != "SUCCESS":
        step = nonrequired_step(rollup, nonrequired)
    green = required_green and "wait" not in step
    if not rollup_approved(rollup, live):
        act = {"action": "wait", "why": "an approval of the rollup head"}
        # Asked again after ASK_AGAIN_SECONDS: the approve job may have done
        # nothing, or a sweep may have dismissed its approval.
        asked = iso_seconds(manifest.get("approval_asked"))
        if cfg.auto_approve and (asked is None or now - asked >= ASK_AGAIN_SECONDS):
            act["ask_approval"] = True
    elif not required_green:
        act = {"action": "wait", "why": "the rollup's required checks are running"}
    elif "wait" in step:
        act = {"action": "wait", "why": step["wait"]}
    elif no_queue:
        act = {"action": "wait", "why": "dev has no merge queue that lands with merge commits"}
    else:
        act = {"action": "enqueue"}
        if "alert" in step:
            act["why"] = f"a check that is not required is red: {step['alert']}"
            if not manifest.get("nonrequired_alerted"):
                act["nonrequired_alert"] = step["alert"]
    if rollup.get("missing_from_queue") and act["action"] in ("wait", "enqueue"):
        missing = "missing from the queue with no removal event"
        if act["action"] == "enqueue":
            act["why"] = f"{missing}: re-enqueued" + (f"; {act['why']}" if act.get("why") else "")
        else:
            act["why"] = f"{missing}: waits for {act.get('why') or 'its checks'}"
    if green and manifest.get("retried") and not manifest.get("passed_on_retry"):
        act["passed_on_retry"] = manifest["retried"]
    return act


def rollup_view(node: dict, cfg: Config, required: list) -> dict | None:
    """An open rollup pull request, or None if it is not the train's own."""
    author = node.get("author") or {}
    if author.get("__typename") != "Bot" or bot_login(author.get("login")) != cfg.train_login:
        return None
    if not (node.get("headRefName") or "").startswith(BRANCH_PREFIX) or node.get(
        "isCrossRepository"
    ):
        return None
    try:
        manifest = parse_manifest(node.get("body") or "")
    except ValueError:
        # Counters lost; the head check below closes it and the members re-batch.
        manifest = {"schema": SCHEMA, "id": node["headRefName"][len(BRANCH_PREFIX):],
                    "head_sha": None, "members": []}
    # The members are the rollup's merge commits (GitHub.attach_chains); the
    # body only names them for people and keeps the counters.
    chain = node.get("_chain")
    named = {m["pr"]: m for m in manifest["members"]}
    manifest = {
        **manifest,
        "members": [
            {"branch": "", "title": "", **named.get(pr, {}), "pr": pr, "head_sha": head}
            for pr, head in chain or []
        ],
    }
    events = (node.get("timelineItems") or {}).get("nodes", [])
    removals = [
        e for e in events if e.get("__typename") == "RemovedFromMergeQueueEvent"
    ]
    head = node["headRefOid"]
    reviews = (node.get("reviews") or {}).get("nodes", [])
    approvals = approvals_on_head(reviews, head, cfg.train_login)
    return {
        "number": node["number"],
        "id": node.get("id"),
        "head_sha": head,
        "branch": node["headRefName"],
        "in_queue": bool(node.get("isInMergeQueue")),
        "auto_merge": node.get("autoMergeRequest") is not None,
        "chain_ok": chain is not None,
        # People with write access who approved this head (rollup_approved
        # leaves out the members' authors), and the approver App.
        "person_approvers": {
            login
            for login in approvals
            if (node.get("_permissions") or {}).get(login) in WRITE
        },
        "app_approved": bool(cfg.approver) and "bot:" + cfg.approver in approvals,
        "checks": check_states(head_contexts(node), required),
        # attach_checks read them (needs_checks); else they read as missing.
        "checks_read": "_check_runs" in node,
        "failed_at": failed_at(head_contexts(node), required),
        "rollup_state": rollup_state(node),
        "removals": len(removals),
        # Wiped: its newest queue event is an entry and it is not in the
        # queue. Pausing the queue ruleset empties the queue and writes no
        # removal event (7 and 8 Dec 2026).
        "missing_from_queue": not node.get("isInMergeQueue")
        and bool(events)
        and events[-1].get("__typename") == "AddedToMergeQueueEvent",
        "last_removal_reason": removals[-1].get("reason") if removals else None,
        "last_removal_at": removals[-1].get("createdAt") if removals else None,
        # GitHub's own queue also removes entries with reason "manual"
        # (github-merge-queue, a Bot): only a person's removal releases.
        "last_removal_by_person": bool(removals)
        and ((removals[-1].get("actor") or {}).get("__typename") == "User"),
        "manifest": manifest,
    }


def dev_claims(data: dict) -> dict:
    """migration_claims() of the migrations on dev's tip only."""
    claims: dict = {}
    for app, names in (data.get("dev_migrations") or {}).items():
        for name in names:
            match = re.match(r"(\d{4})_", name)
            if match:
                claims.setdefault((app, match[1]), []).append(("dev", name, None))
    return claims


def file_claims(
    data: dict,
    live: dict,
    kept_rollups: list,
    open_rollup_numbers: set | frozenset | None = None,
) -> dict:
    """path -> (where, owner_pr) for every file already touched by a kept open
    rollup (including one splitting this tick) or an active merge-queue entry.
    Excludes rollups closing/rebuilding this tick so their freed members can
    re-batch immediately."""
    claims: dict = {}
    skip_numbers = (
        {r["number"] for r in kept_rollups}
        if open_rollup_numbers is None
        else set(open_rollup_numbers)
    )
    for rollup in kept_rollups:
        label = f"rollup #{rollup['number']}"
        for member in rollup["manifest"]["members"]:
            m = live.get(member["pr"])
            for path in (m or {}).get("files") or ():
                claims.setdefault(path, (label, member["pr"]))
    entries = ((data["repository"].get("mergeQueue") or {}).get("entries") or {}).get("nodes", [])
    for entry in entries:
        pr = entry["pullRequest"]
        num = pr["number"]
        if num in skip_numbers:
            continue
        label = f"the queue (#{num})"
        live_member = live.get(num)
        if live_member is not None and live_member.get("files"):
            paths = live_member["files"]
        else:
            paths = tuple(
                item["path"]
                for item in (pr.get("files") or {}).get("nodes", [])
                if item.get("path")
            )
        for path in paths:
            claims.setdefault(path, (label, num))
    return claims


def file_clash(m: dict, claims: dict) -> tuple[str, str] | None:
    """(where, path) if any file of `m` is already claimed by another in-flight
    rollup or active merge-queue entry; else None."""
    for path in sorted(m.get("files") or ()):
        hit = claims.get(path)
        if hit and hit[1] != m["number"]:
            return hit[0], path
    return None


def migration_claims(data: dict, live: dict, rollups: list) -> dict:
    """(app, number) -> [(where, file, pull request or None)] of every
    migration already on dev, in an open rollup or in the merge queue."""
    claims = dev_claims(data)
    for rollup in rollups:
        for member in rollup["manifest"]["members"]:
            m = live.get(member["pr"])
            for app, num, name in (m or {}).get("migrations") or ():
                claims.setdefault((app, num), []).append(
                    (f"rollup #{rollup['number']}", name, member["pr"])
                )
    entries = ((data["repository"].get("mergeQueue") or {}).get("entries") or {}).get("nodes", [])
    for entry in entries:
        pr = entry["pullRequest"]
        for app, num, name in added_migrations((pr.get("files") or {}).get("nodes", [])):
            claims.setdefault((app, num), []).append((f"the queue (#{pr['number']})", name, pr["number"]))
    return claims


def migration_clash(m: dict, claims: dict) -> list:
    """['<app>/migrations/<file> vs <where>: <file>'] for each migration this
    pull request adds whose number its app already has elsewhere."""
    out = []
    for app, num, name in sorted(m["migrations"]):
        for where, other, owner in claims.get((app, num), []):
            if owner != m["number"] and other != name:
                out.append(f"{app}/migrations/{name} vs {where}: {other}")
    return out


def iso_seconds(stamp: str) -> float | None:
    try:
        return float(calendar.timegm(time.strptime(stamp, "%Y-%m-%dT%H:%M:%SZ")))
    except (TypeError, ValueError):
        return None


def plan(
    data: dict,
    required: list,
    cfg: Config,
    failures: dict | None = None,
    dev_red: dict | None = None,
    dev_red_then: dict | None = None,
) -> dict:
    """The whole tick as data. Pure: tests feed it built payloads.

    `failures` maps a red rollup's number to 'infra' or 'red' (from its
    failed job logs); a red rollup missing from it counts as 'red'.
    `dev_red` maps a rollup's number to its jobs that dev's newest finished
    push run also fails, and `dev_red_then` those dev failed when the
    rollup's red run started (see rollup_action). `data["now"]` is the tick's
    time in epoch seconds (default: now).
    """
    failures, dev_red = failures or {}, dev_red or {}
    now = data.get("now") or time.time()
    repo = data["repository"]
    paused = list(data.get("base_red") or [])
    dev_sha = ((repo.get("dev") or {}).get("target") or {}).get("oid")
    # GraphQL gives null for a branch with no merge queue: then nothing is
    # built, enqueued or sent alone, and nothing falls back to a plain merge.
    no_queue = repo.get("mergeQueue") is None
    # Members show as merged only when the rollup lands with a merge commit:
    # under squash or rebase they stay open and ride again. Any other method,
    # or none read, pauses the train like no queue. GitHub.gather fills
    # `configuration` from the branch rules API.
    method = ((repo.get("mergeQueue") or {}).get("configuration") or {}).get("mergeMethod")
    wrong_method = not no_queue and method != "MERGE"
    queue = [
        e["pullRequest"]["number"]
        for e in ((repo.get("mergeQueue") or {}).get("entries") or {}).get("nodes", [])
    ]
    admitted = [member_view(n, required, cfg.train_login) for n in repo["admitted"]["nodes"]]
    live = {m["number"]: m for m in admitted}
    rollups = [
        r
        for r in (rollup_view(n, cfg, required) for n in repo["rollups"]["nodes"])
        if r
    ]
    for rollup in rollups:
        # The loop's memory (track_unmergeable): read only with the check on.
        rollup["unmergeable_since"] = (data.get("unmergeable_since") or {}).get(rollup["number"])
        rollup["stalled"] = (data.get("stalled") or {}).get(rollup["number"])

    actions, reserved, evicted, held, solo, suspects = [], {}, {}, {}, [], {}
    solo_reds: list = []
    on_dev = dev_claims(data)
    adoptable_pos = (
        dict(adoptable(repo))
        if cfg.adopt_queued and not data.get("adopt_paused") and not (paused or no_queue or wrong_method)
        else {}
    )
    adoptable_in_rollup = frozenset(
        pr
        for pr in adoptable_pos
        if (m := live.get(pr)) is not None and m["adopted_sha"] != m["head_sha"]
    )
    # Rollups whose split halves are open: execute opens the halves, then
    # closes the parent, so a failure in between (or a second loop) left
    # the parent open; splitting it again would open each half twice.
    split_parents = {r["manifest"].get("parent") for r in rollups} - {None}
    for rollup in rollups:
        number = rollup["number"]
        act = rollup_action(
            rollup, live, failures.get(number), cfg, bool(paused), dev_red.get(number),
            no_queue or wrong_method, now, (data.get("nonrequired_red") or {}).get(number),
            (dev_red_then or {}).get(number), adoptable_in_rollup,
        )
        if act["action"] == "split" and rollup["manifest"].get("id") in split_parents:
            act = {"action": "rebuild", "drop": [], "signal": act.get("signal"),
                   "why": "its split halves are open already: closed, the members not in them re-batch"}
        if act["action"] == "enqueue":
            # Dev may have landed a migration with a member's number since the
            # rollup was built: two leaves fail `migrate` in the queue. The
            # member gets its clash label below, and the rest re-batch.
            clashed = [
                m["pr"]
                for m in rollup["manifest"]["members"]
                if m["pr"] in live and migration_clash(live[m["pr"]], on_dev)
            ]
            if clashed:
                act = {
                    "action": "rebuild",
                    "drop": clashed,
                    "why": "a member's migration number is on dev now",
                }
        if (
            not rollup["in_queue"]
            and act["action"] in ("wait", "enqueue", "retry", "hold")
            and adoptable_in_rollup
        ):
            dupes = [
                {
                    **solo_entry(live[member["pr"]], "adopted"),
                    "position": adoptable_pos[member["pr"]],
                    "queue": len(queue),
                }
                for member in rollup["manifest"]["members"]
                if member["pr"] in adoptable_in_rollup and live[member["pr"]]["in_queue"]
            ]
            if dupes:
                act["dequeue_members"] = dupes
        act["rollup"] = number
        actions.append(act)
        # A released rollup's members get train:hold this tick: never re-batched.
        if act["action"] in ("wait", "enqueue", "retry", "requeue", "split", "hold", "release", "park"):
            for member in rollup["manifest"]["members"]:
                reserved[member["pr"]] = number
                if act["action"] == "hold":
                    held[member["pr"]] = number
        elif act["action"] == "evict":
            evicted[act["pr"]] = act["sha"]
        elif act["action"] == "close-red" and act.get("suspect"):
            s = act["suspect"]
            if (live.get(s["pr"]) or {}).get("suspect_sha") == s["sha"]:
                act.pop("suspect")
            else:
                suspects[s["pr"]] = s["sha"]
    # In the queue (or entering it this tick) a rollup holds no slot.
    kept = [
        (a, r)
        for a, r in zip(actions, rollups)
        if a["action"] in ("wait", "enqueue", "retry", "requeue", "hold")
    ]
    queued = sum(1 for a, r in kept if r["in_queue"] or a["action"] == "enqueue")
    new_from_splits = sum(len(a["halves"]) for a in actions if a["action"] == "split")
    building = len(kept) - queued + new_from_splits
    claims = migration_claims(data, live, rollups)
    in_flight_rollups = [
        r for a, r in zip(actions, rollups)
        if a["action"] in ("wait", "enqueue", "retry", "requeue", "hold", "split")
    ]
    claimed_files = file_claims(
        data, live, in_flight_rollups, {r["number"] for r in rollups}
    )

    labels, excluded, eligible, clashes = [], {}, [], []
    for m in admitted:
        if m["number"] in suspects:
            m["suspect_sha"] = suspects[m["number"]]
        if m["number"] in evicted:
            # This tick labels it red; it must not ride the next batch.
            m["labels"] = m["labels"] | {RED_LABEL}
            m["red_sha"] = evicted[m["number"]]
        elif RED_LABEL in m["labels"] and m["red_sha"] not in (None, m["head_sha"]):
            labels.append(
                {"pr": m["number"], "remove": RED_LABEL, "why": "new head since red"}
            )
            m["labels"] = m["labels"] - {RED_LABEL}
        reason = exclusion(m, cfg, reserved, dev_sha)
        if (
            isinstance(reason, str)
            and reason.startswith(CHECKS_NOT_GREEN)
            and not m.get("checks_read", True)
            and m["rollup_state"] == "SUCCESS"
        ):
            # needs_checks skipped the read because a later rule holds it
            # (a release-please file, a solo marker): name that rule, not
            # "missing" checks. Only a holding reason; never an Alone one.
            behind = exclusion({**m, "checks": dict.fromkeys(m["checks"], "success")}, cfg, reserved, dev_sha)
            if behind is not None and not isinstance(behind, Alone):
                reason = behind
        if reason == SOLO_RED_PENDING:
            seen = (data.get("solo_red") or {}).get(m["number"])
            if seen is None:
                reason = SOLO_RED_PENDING + " (not read yet)"
            elif paused:
                reason = "sent alone, removed red while the base is red: waits for dev"
            elif seen["class"] == "unread":
                reason = SOLO_RED_UNREAD
            elif seen["class"] != "test":
                # Infra or an unexplained red (the base, an entry ahead):
                # sent again within SOLO_TRIES; only a test that failed its
                # in-job retry too is the head's own red.
                reason = exclusion({**m, "solo_sha": None}, cfg, reserved, dev_sha)
            else:
                solo_reds.append({"pr": m["number"], "sha": m["head_sha"], "runs": seen["runs"]})
                reason = "red alone in the queue on this head"
        if m["number"] in held:
            reason = f"held: base red (rollup #{held[m['number']]})"
        clash = migration_clash(m, claims)
        if CLASH_LABEL in m["labels"] and not clash:
            labels.append({"pr": m["number"], "remove": CLASH_LABEL, "why": "no migration clash"})
        if clash and (reason is None or isinstance(reason, Alone)):
            reason = "migration number taken: " + "; ".join(clash)
            clashes.append(
                {
                    "pr": m["number"],
                    "head_sha": m["head_sha"],
                    "clash": clash,
                    "label": CLASH_LABEL not in m["labels"],
                    "comment": m["clash_sha"] != m["head_sha"],
                }
            )
        unit = deferred_conflict(data, m, dev_sha)
        if reason is None and unit:
            reason = f"conflicts with {unit} (git merge-tree): waits until dev or its head moves"
        if reason is None:
            since = iso_seconds(ready_since(m, cfg))
            is_overdue = bool(since and now - since >= cfg.max_wait_min * 60)
            if not is_overdue:
                overlap = file_clash(m, claimed_files)
                if overlap:
                    reason = f"touches file already in flight in {overlap[0]} ({overlap[1]}): waits a tick"
        if reason is None:
            eligible.append(m)
            continue
        excluded[m["number"]] = reason
        if isinstance(reason, Alone):
            solo.append(solo_entry(m, reason))
    ordered = round_robin(eligible)
    cap = queued_cap(cfg, ((repo.get("mergeQueue") or {}).get("configuration") or {}).get("maximumEntriesToBuild"))
    slots = train_slots(cfg, building, queued, cap[0])
    stopped = bool(paused) or no_queue or wrong_method
    # Adoption: pull requests waiting in the queue that would ride if they
    # were not queued, back of the queue first, once per head. They fill the
    # batches after the others and are taken out of the queue only if a
    # batch takes them (execute).
    adoption = "on" if cfg.adopt_queued else "off (DEVFLOW_TRAIN_ADOPT_QUEUED is not true)"
    if cfg.adopt_queued and data.get("adopt_paused"):
        adoption = f"paused: {data['adopt_paused']}"
    adopted, positions = [], {}
    for number, position in adoptable(repo) if adoption == "on" and not stopped else ():
        m = live.get(number)
        if len(adopted) >= cfg.max_adopt:
            break
        if m is None or m["adopted_sha"] == m["head_sha"] or number in held:
            continue
        if adopt_conflicted(data, number, m["head_sha"], dev_sha) or deferred_conflict(data, m, dev_sha):
            continue
        if exclusion(m, cfg, reserved, dev_sha, adopt=True) is None and not migration_clash(m, claims):
            if file_clash(m, claimed_files):
                continue
            adopted.append(m)
            positions[number] = position
    overdue = frozenset(
        m["number"]
        for m in ordered
        if (iso_seconds(ready_since(m, cfg)) or now) <= now - cfg.max_wait_min * 60
    )
    batches = (
        []
        if stopped
        else plan_batches(
            ordered + adopted,
            slots,
            cfg.max_batch,
            cfg.min_batch,
            overdue,
            now,
            risky_batch_cap=cfg.risky_batch_cap,
        )
    )
    batched = {m["number"] for b in batches for m in b}
    adopt = [
        {**solo_entry(m, "adopted"), "position": positions[m["number"]], "queue": len(queue)}
        for m in adopted
        if m["number"] in batched
    ]
    for entry in adopt:
        excluded.pop(entry["pr"], None)
    # Only a remainder too small for a free slot goes alone after the wait;
    # with every slot taken, a candidate waits for one.
    free = len(batches) < slots
    for m in ordered:
        since = iso_seconds(ready_since(m, cfg))
        if free and m["number"] not in batched and since and now - since >= cfg.max_wait_min * 60:
            solo.append(
                solo_entry(m, f"waited {cfg.max_wait_min} min for a batch of {cfg.min_batch}")
            )
    # Two pull requests that add a migration to one app never reach the queue
    # in one tick: the batches go first, then solos in order. A later one
    # waits a tick, when migration_claims sees the first in the queue.
    taken = {app for b in batches for m in b for app in m["migration_apps"]}
    sent = []
    for entry in solo:
        mine = live[entry["pr"]]["migration_apps"]
        if mine & taken:
            excluded[entry["pr"]] = "adds a migration to an app another pull request takes this tick: waits a tick"
            continue
        taken |= mine
        sent.append(entry)
    solo = sent
    return {
        "paused_by": paused,
        "no_queue": no_queue,
        "queue_method": method,
        "dev_sha": dev_sha,
        "queue_entries": len(queue),
        "queue_states": queue_states(repo),
        "rollup_actions": actions,
        "label_changes": labels,
        "excluded": excluded,
        "eligible": [m["number"] for m in ordered],
        "train_slots": slots,
        "slots_why": slots_reason(cfg, building, queued, cap),
        "rollups_building": building,
        "rollups_queued": queued,
        "batches": [[m["number"] for m in b] for b in batches],
        "adoption": adoption,
        # Batched members the train takes out of the merge queue first.
        "adopt": adopt,
        # Each goes to the queue on its own: auto-merge by the train App.
        "solo": [] if stopped else solo,
        # Heads sent alone that the queue removed for their own red: train:red.
        "solo_red": solo_reds,
        "migration_clashes": clashes,
        "stuck": stuck_entries(repo, now, data.get("ci_started")),
        "_members": live,
        "_rollups": {r["number"]: r for r in rollups},
    }


def stuck_entries(repo: dict, now: float, ci_started: dict | None = None) -> list:
    """[{pr, oid, minutes}] of the queue entries GitHub builds
    (AWAITING_CHECKS) whose group's CI started more than STUCK_MINUTES ago.

    `ci_started` maps a group commit to the epoch seconds of its earliest
    workflow run (GitHub.attach_ci_starts). The commit date does not do: GitHub
    rebuilds a group after an entry ahead leaves, and the commit keeps its
    creation date while its CI starts much later (8 Dec 2026: a group made at
    05:36Z ran from 07:08Z, healthy). A commit with no run yet never alerts;
    "group created but CI never started" is a different condition and could
    get its own alert one day."""
    started = ci_started or {}
    out = []
    for entry in ((repo.get("mergeQueue") or {}).get("entries") or {}).get("nodes", []):
        commit = entry.get("headCommit") or {}
        since = started.get(commit.get("oid"))
        if entry.get("state") != "AWAITING_CHECKS" or since is None:
            continue
        minutes = int((now - since) // 60)
        if minutes > STUCK_MINUTES:
            out.append(
                {"pr": entry["pullRequest"]["number"], "oid": commit.get("oid"), "minutes": minutes}
            )
    return out


def queue_states(repo: dict) -> list:
    """[[position, pull request, state]] of every queue entry, in order."""
    entries = ((repo.get("mergeQueue") or {}).get("entries") or {}).get("nodes", [])
    return [
        [e.get("position"), (e.get("pullRequest") or {}).get("number"), e.get("state")]
        for e in sorted(entries, key=lambda e: e.get("position") or 0)
    ]


def stale_queue_runs(runs: list, groups: set, now: float, limit: int = STALE_RUNS_PER_TICK) -> list:
    """The unfinished merge_group runs of dev's queue whose head is no
    current entry's group commit (`groups`) and that started over
    STALE_RUN_MINUTES ago, oldest first, at most `limit`. The branch only
    scopes them to dev's queue: an old gh-readonly-queue/dev/* branch stays,
    so it never shows a run is live. A run of a group that just landed may
    still be running a check the queue no longer reads: cancelling it is
    harmless."""
    out, seen = [], set()
    for r in runs:
        made = iso_seconds(r.get("created_at"))
        if r.get("id") in seen:
            continue
        seen.add(r.get("id"))
        if (
            r.get("event") == "merge_group"
            and (r.get("head_branch") or "").startswith(f"gh-readonly-queue/{BASE}/")
            and r.get("status") in STALE_RUN_STATES
            and r.get("head_sha") not in groups
            and made is not None
            and now - made >= STALE_RUN_MINUTES * 60
        ):
            out.append(r)
    return sorted(out, key=lambda r: r["created_at"])[:limit]


def solo_entry(m: dict, why: str) -> dict:
    return {
        "pr": m["number"],
        "id": m["id"],
        "head_sha": m["head_sha"],
        "why": str(why),
        # Live.solo: a fork's run never has the private package, and the
        # label workflow does not re-run it, so a fork is not held for one.
        "fork": m["fork"],
        "full_label": CI_FULL_LABEL in m["labels"],
    }


def metrics_gap(runs: list, jobs_of) -> tuple:
    """(why, rerun): why the head's newest Backend CI pull_request run is not
    a green run with the Metrics legs (None when it is), and that run's id
    when it is a green first attempt without them, which the train may re-run
    once with ci:full on. `runs` are the workflow's runs on the head;
    `jobs_of(run)` lists that run's latest attempt's jobs."""
    if not runs:
        return "no Backend CI run on this head", None
    # A re-run keeps its run id and starts again: the newest start decides,
    # as it does for the required check.
    run = max(runs, key=lambda r: r.get("run_started_at") or r.get("created_at") or "")
    state = (run.get("status"), run.get("conclusion"))
    if state != ("completed", "success"):
        return f"Backend CI run {run.get('id')} is {state[0]}/{state[1]}", None
    metrics = [j for j in jobs_of(run) if METRICS_SHARD.fullmatch(j.get("name") or "")]
    if not metrics:
        # A run already re-run that still has none (the label read failed, or
        # the plan selected no backend) is left to a person: never a loop.
        first = (run.get("run_attempt") or 1) == 1
        return f"Backend CI run {run['id']} ran without the Metrics legs", run["id"] if first else None
    if any(j.get("conclusion") != "success" for j in metrics):
        return f"Backend CI run {run['id']} has a Metrics leg that did not pass", None
    return None, None


def tree_parity(candidate: dict, landed: dict) -> bool:
    """A landing is valid only if dev got exactly the tree the queue tested."""
    tree = (candidate.get("tree") or {}).get("sha")
    return bool(tree) and tree == (landed.get("tree") or {}).get("sha")


# --- Conflict check (DEVFLOW_TRAIN_CONFLICT_CHECK) ------------------------------

# An own rollup UNMERGEABLE in the queue with no group commit this long is
# rebuilt: GitHub could not merge it, skips it and removes it with
# merge_conflict only later. A built entry whose speculative checks failed
# also reports UNMERGEABLE, with headCommit set; normal queue-red logic
# handles that once the queue evicts it.
UNMERGEABLE_SECONDS = 180
# Rollups that stay open after this tick's actions.
OPEN_ACTIONS = ("wait", "enqueue", "retry", "requeue", "hold")


def track_unmergeable(prev: dict, entries: list, now: float) -> dict:
    """pr -> when the loop first saw its queue entry UNMERGEABLE with no
    group commit, for the entries that still are."""
    return {
        e["pullRequest"]["number"]: prev.get(e["pullRequest"]["number"], now)
        for e in entries
        if e.get("state") == "UNMERGEABLE" and not (e.get("headCommit") or {}).get("oid")
    }


def units_key(repo: dict) -> tuple:
    """The queue's entries and the open rollups, by number and head: a
    deferral made against other units is tested again (tick)."""
    entries = ((repo.get("mergeQueue") or {}).get("entries") or {}).get("nodes", [])
    return (
        tuple(sorted((e["pullRequest"]["number"], e["pullRequest"].get("headRefOid") or "") for e in entries)),
        tuple(sorted((n["number"], n.get("headRefOid") or "") for n in repo["rollups"]["nodes"])),
    )


def deferred_conflict(data: dict, m: dict, dev_sha: str | None) -> str | None:
    """The unit a pull request conflicted with when the loop last deferred
    it, while its head and dev are the ones it was deferred on (tick also
    forgets it once the queue or the open rollups change)."""
    seen = (data.get("conflict_deferred") or {}).get(m["number"])
    if seen and seen[:2] == (m["head_sha"], dev_sha):
        return seen[2]
    return None


def queue_units(repo: dict, result: dict) -> tuple:
    """What a new rollup lands behind, as git sees it: (tip, ahead).

    tip is (label, commit): the merge group commit of the last entry GitHub
    built (it holds dev and every built entry before it), else dev's tip.
    ahead is [(label, commit)] in landing order: the heads of the QUEUED
    entries behind it, then the open rollups not in the queue, then the
    members of this tick's split halves and this tick's solos. This tick's
    batch members are left out (an adoptee is also a QUEUED entry), and so
    are rollups this tick closes. An entry with no head read raises: the
    check then fails open instead of testing against less than the queue."""
    batched = {pr for batch in result["batches"] for pr in batch}
    closing = {a["rollup"] for a in result["rollup_actions"] if a["action"] not in OPEN_ACTIONS}
    entries = sorted(
        ((repo.get("mergeQueue") or {}).get("entries") or {}).get("nodes", []),
        key=lambda e: e.get("position") or 0,
    )
    built = [e for e in entries if (e.get("headCommit") or {}).get("oid")]
    if built:
        last = built[-1]
        tip = (f"the queue's built groups (through #{last['pullRequest']['number']})",
               last["headCommit"]["oid"])
        floor = last.get("position") or 0
    else:
        tip, floor = ("dev", result["dev_sha"]), 0
    ahead = [
        (f"queued #{e['pullRequest']['number']}", e["pullRequest"]["headRefOid"])
        for e in entries
        if e.get("state") == "QUEUED"
        and (e.get("position") or 0) > floor
        and e["pullRequest"]["number"] not in batched | closing
    ]
    rollups = result["_rollups"]
    for act in result["rollup_actions"]:
        rollup = rollups[act["rollup"]]
        if act["action"] in OPEN_ACTIONS and not rollup["in_queue"]:
            ahead.append((f"open rollup #{rollup['number']}", rollup["head_sha"]))
    for act in result["rollup_actions"]:
        if act["action"] == "split":
            heads = {m["pr"]: m["head_sha"] for m in rollups[act["rollup"]]["manifest"]["members"]}
            ahead += [
                (f"#{pr} (split from rollup #{act['rollup']})", heads[pr])
                for half in act["halves"]
                for pr in half
                if pr in heads
            ]
    ahead += [(f"solo #{e['pr']}", e["head_sha"]) for e in result["solo"]]
    return tip, ahead


def defer_conflicts(tip: tuple, ahead: list, batches: list, merge, min_batch: int = 1) -> dict:
    """Simulate the queue with `merge` and take out each batch member that
    would conflict. Pure: `merge(base, head)` returns the merged commit, or
    None for a conflict, and raises on any other failure.

    Start from `tip`, merge each unit `ahead` in order (one that conflicts
    is skipped, as the queue skips it), then each batch member in order. A
    member that conflicts leaves its batch and is charged to the first unit
    whose merged state it conflicts with. A batch left with fewer than
    `min_batch` members is dropped and its members wait a tick (they would
    not pay for a rollup's run: Live.open_rollup). Returns {"batches": [[pr]],
    "deferred": {pr: unit}, "dropped": [pr]}."""
    sim = tip[1]
    steps = [(tip[0], sim)]  # (unit, the simulated state after it)
    for label, head in ahead:
        merged = merge(sim, head)
        if merged is not None:
            sim = merged
            steps.append((label, sim))

    def culprit(head: str, trail: list) -> str:
        for label, state in trail:
            if merge(state, head) is None:
                return label
        return trail[-1][0]

    kept, deferred, dropped = [], {}, []
    for batch in batches:
        trial, chosen, trail = sim, [], list(steps)
        for pr, head in batch:
            merged = merge(trial, head)
            if merged is None:
                deferred[pr] = culprit(head, trail)
                continue
            trial = merged
            chosen.append(pr)
            trail.append((f"#{pr} (this tick's batch)", trial))
        if chosen and len(chosen) >= min_batch:
            kept.append(chosen)
            sim, steps = trial, trail
        else:
            dropped += chosen
    return {"batches": kept, "deferred": deferred, "dropped": dropped}


class GitError(RuntimeError):
    pass


class GitMerger:
    """git merge-tree in the workflow's bare, blobless clone of dev. Nothing
    is pushed: a merged state is a local commit only, so the next merge can
    build on it. git runs with an environment of its own: no token, no App
    key, no prompt, no user or system config. Blobs come on demand from the
    public repository, without credentials."""

    # One tick's check, all git calls together: past it the check fails open.
    BUDGET_SECONDS = 60

    def __init__(self, git_dir: str, budget: float = BUDGET_SECONDS):
        if not git_dir or not os.path.isdir(git_dir):
            raise GitError(f"no clone at {git_dir or '(DEVFLOW_TRAIN_GIT_DIR unset)'}")
        self.git_dir = git_dir
        self.deadline = time.monotonic() + budget

    def env(self) -> dict:
        who = "devflow-train-probe"
        return {
            "PATH": os.environ.get("PATH", "/usr/bin:/bin"),
            "HOME": self.git_dir,
            "LC_ALL": "C",
            "GIT_DIR": self.git_dir,
            "GIT_CONFIG_NOSYSTEM": "1",
            "GIT_CONFIG_GLOBAL": os.devnull,
            "GIT_TERMINAL_PROMPT": "0",
            "GIT_AUTHOR_NAME": who,
            "GIT_AUTHOR_EMAIL": f"{who}@invalid",
            "GIT_COMMITTER_NAME": who,
            "GIT_COMMITTER_EMAIL": f"{who}@invalid",
        }

    def git(self, *args: str, ok=(0,)) -> subprocess.CompletedProcess:
        left = self.deadline - time.monotonic()
        if left <= 0:
            raise GitError(f"over the {self.BUDGET_SECONDS} s budget before git {args[0]}")
        try:
            out = subprocess.run(
                ["git", *args], env=self.env(), capture_output=True, text=True,
                timeout=left, check=False,
            )
        except (OSError, subprocess.SubprocessError) as err:
            raise GitError(f"git {args[0]}: {err}") from err
        if out.returncode not in ok:
            raise GitError(f"git {args[0]} exited {out.returncode}: {out.stderr.strip()[:300]}")
        return out

    def fetch(self, commits: list):
        """The commits by id, without blobs; one that is already here costs
        nothing."""
        want = sorted({c for c in commits if c})
        if want:
            self.git("fetch", "--quiet", "--no-tags", "--filter=blob:none", "origin", *want)

    def merge(self, base: str, head: str) -> str | None:
        """The commit merging `head` into `base`, or None on a conflict.
        merge-tree exits 1 on a conflict, but also on an object it cannot
        find; only a conflict prints the tree it wrote. Any other failure
        raises."""
        out = self.git("merge-tree", "--write-tree", "--no-messages", base, head, ok=(0, 1))
        tree = out.stdout.split("\n", 1)[0].strip()
        if not re.fullmatch(r"[0-9a-f]{40}|[0-9a-f]{64}", tree):
            raise GitError(f"git merge-tree exited {out.returncode}: {out.stderr.strip()[:300]}")
        if out.returncode == 1:
            return None
        commit = self.git("commit-tree", tree, "-p", base, "-p", head, "-m", "devflow-train probe")
        return commit.stdout.strip()


def check_conflicts(result: dict, repo: dict, cfg: Config, merger=None) -> dict | None:
    """Run defer_conflicts on this tick's batches (DEVFLOW_TRAIN_CONFLICT_CHECK
    is log or on). In "on" the batches lose the deferred members, and they
    and the members of a dropped batch go to `excluded`; "log" only prints.
    Any git failure logs a warning and changes nothing (fail open). Returns
    what was found, or None if nothing ran."""
    members = result["_members"]
    try:
        merger = merger or GitMerger(cfg.git_dir)
        tip, ahead = queue_units(repo, result)
        batches = [[(pr, members[pr]["head_sha"]) for pr in batch] for batch in result["batches"]]
        merger.fetch([tip[1]] + [c for _, c in ahead] + [c for b in batches for _, c in b])
        # plan_batches and Live.open_rollup clamp the minimum the same way.
        least = max(1, min(cfg.min_batch, cfg.max_batch))
        found = defer_conflicts(tip, ahead, batches, merger.merge, least)
    except Exception as err:  # noqa: BLE001 - fail open: the plan stays as it was
        print(f"::warning title=train conflict check::not run, batches unchanged: {err}", flush=True)
        return None
    verb = "would defer" if cfg.conflict_check == "log" else "deferred"
    for pr, unit in found["deferred"].items():
        print(f"train conflict check: {verb} #{pr}: conflicts with {unit}", flush=True)
    for pr in found["dropped"]:
        print(f"train conflict check: {verb} #{pr}: its batch fell below {least}", flush=True)
    if cfg.conflict_check == "on":
        result["batches"] = found["batches"]
        batched = {pr for batch in found["batches"] for pr in batch}
        result["adopt"] = [e for e in result.get("adopt") or () if e["pr"] in batched]
        for pr, unit in found["deferred"].items():
            result["excluded"][pr] = f"conflicts with {unit} (git merge-tree): waits until dev or its head moves"
        for pr in found["dropped"]:
            result["excluded"][pr] = f"its batch fell below {least} after a conflict: waits a tick"
    return {"mode": cfg.conflict_check, **found}


# --- GitHub ------------------------------------------------------------------

PR_FIELDS = """
  id number title body isDraft isCrossRepository baseRefName headRefName headRefOid
  headRepository { nameWithOwner }
  author { __typename login } mergeable isInMergeQueue reviewDecision changedFiles
  additions deletions createdAt
  autoMergeRequest { enabledAt }
  labels(first: 50) { nodes { name } }
  files(first: 100) { nodes { path changeType } }
  reviews(last: 50) { nodes { state authorAssociation submittedAt body commit { oid } author { __typename login } editor { login } } }
  commits(last: 1) { nodes { commit { oid statusCheckRollup { id state } } } }
  comments(last: 50) { totalCount nodes { databaseId body author { __typename login } } }
  timelineItems(last: 20, itemTypes: [ADDED_TO_MERGE_QUEUE_EVENT, REMOVED_FROM_MERGE_QUEUE_EVENT]) {
    nodes { __typename ... on RemovedFromMergeQueueEvent { reason createdAt actor { __typename login } } }
  }
"""


# A page of 50 nodes with these bodies can time out (HTTP 502).
PAGE_SIZE = 25
MAX_PAGES = 40  # 1,000 pull requests, GitHub search's own cap
# The candidates: open pull requests into dev that GitHub reports approved,
# rollups aside. No status: qualifier: search keeps the status a pull request
# had when it was last indexed, and filed 9 of 10 green ones as pending
# (7 Dec 2026). Each node's statusCheckRollup and its required check runs
# decide (exclusion); members of open rollups are read by number.
CANDIDATES = f'is:pr is:open base:{BASE} review:approved draft:false -label:"{ROLLUP_LABEL}"'
REPO_VARS = "query($owner: String!, $name: String!{}) {{ repository(owner: $owner, name: $name) {{ {} }} }}"
PAGE = "{{ pageInfo {{ hasNextPage endCursor }} nodes {{ {} }} }}"

# Check runs are not read in these queries: a CI run on one head has over
# 100 check runs and the aggregates finish last, so a head's first 100
# contexts miss them, and filtered lookups per pull request exceed GraphQL's
# resource limits. A search page with them times out (HTTP 502).
# GitHub.heads_check_runs reads them by each head's statusCheckRollup id
# (taken with the head it judges), CONTEXTS_BATCH heads a query, page by page.
CONTEXTS_BATCH = 20
CONTEXTS_PAGE = 100
# A head with more contexts than this many pages is read over REST.
MAX_CONTEXT_PAGES = 10


def queue_query() -> str:
    """Dev's tip and one page of its queue's entries: place, state, group
    commit (null until GitHub builds the entry), head, and the files each
    adds. The queue's settings come from GitHub.queue_settings."""
    return REPO_VARS.format(
        ", $after: String",
        f'dev: ref(qualifiedName: "refs/heads/{BASE}") {{ target {{ oid }} }} '
        f'mergeQueue(branch: "{BASE}") {{ '
        "entries(first: 100, after: $after) "
        + PAGE.format(
            "position state jump solo headCommit { oid committedDate }"
            " pullRequest { number headRefOid files(first: 100) { nodes { path changeType } } }"
        )
        + " }",
    )


def rollups_query() -> str:
    """One page of open rollups."""
    return REPO_VARS.format(
        ", $after: String",
        f'pullRequests(states: OPEN, baseRefName: "{BASE}", labels: ["{ROLLUP_LABEL}"], '
        f"first: {PAGE_SIZE}, after: $after) " + PAGE.format(PR_FIELDS),
    )


def candidates_query() -> str:
    """One page of the CANDIDATES search, with its total (issueCount)."""
    return (
        "query($q: String!, $after: String) { "
        f"search(query: $q, type: ISSUE, first: {PAGE_SIZE}, after: $after) "
        + PAGE.format("... on PullRequest { " + PR_FIELDS + " }").replace("{ pageInfo", "{ issueCount pageInfo", 1)
        + " }"
    )


# GitHub search returns at most this many results for one query.
SEARCH_CAP = 1000
# The first created: window of the candidate search (GitHub.search_all).
SEARCH_EPOCH = calendar.timegm((2020, 1, 1, 0, 0, 0))


def created_range(lo: float, hi: float) -> str:
    fmt = "%Y-%m-%dT%H:%M:%S+00:00"
    return f"created:{time.strftime(fmt, time.gmtime(lo))}..{time.strftime(fmt, time.gmtime(hi))}"


def contexts_query(count: int) -> str:
    """One page of contexts of `count` check rollups: $idN and $afterN."""
    args = ", ".join(f"$id{i}: ID!, $after{i}: String" for i in range(count))
    run = (
        "name status conclusion startedAt completedAt "
        "checkSuite { id app { databaseId } }"
    )
    heads = " ".join(
        f"h{i}: node(id: $id{i}) {{ ... on StatusCheckRollup {{ "
        f"contexts(first: {CONTEXTS_PAGE}, after: $after{i}) {{ pageInfo {{ hasNextPage endCursor }} "
        f"nodes {{ __typename ... on StatusContext {{ state }} "
        f"... on CheckRun {{ {run} }} }} }} }} }}"
        for i in range(count)
    )
    return f"query({args}) {{ {heads} }}"


def members_query(numbers: list) -> str:
    """These pull requests by number, each with its state."""
    return REPO_VARS.format(
        "",
        " ".join(f"pr{n}: pullRequest(number: {n}) {{ state {PR_FIELDS} }}" for n in numbers),
    )


DEQUEUE = "mutation($id: ID!) { dequeuePullRequest(input: {id: $id}) { clientMutationId } }"
# GraphQL error text for a dequeue of a pull request that is not queued and
# an enqueue of one that is (Live.close, Live.enqueue): both mean done.
NOT_QUEUED = re.compile(r"not in (?:a|the) merge queue", re.IGNORECASE)
ALREADY_QUEUED = re.compile(r"already (?:in (?:a|the) merge queue|queued|enqueued)", re.IGNORECASE)


# A call that fails transiently is sent again this many times in all, after
# RETRY_BACKOFF_SECONDS, then twice that (GitHub.request).
READ_TRIES = 3
RETRY_BACKOFF_SECONDS = 2
TRANSIENT_STATUS = (500, 502, 503, 504)


def idempotent(method: str, path: str, body) -> bool:
    """Safe to send again: a read, a GraphQL query (not a mutation), adding
    or removing a label, or a PATCH (it sets fields)."""
    path = path.lstrip("/")
    if method == "GET" or method == "PATCH":
        return True
    if path == "graphql":
        return not str((body or {}).get("query", "")).lstrip().startswith("mutation")
    return "/labels" in path and method in ("POST", "DELETE")


def transient_answer(status: int, out) -> bool:
    """A 5xx: sent again after seconds. A secondary rate limit is not: GitHub
    asks for a minute or more, so it fails the call and the loop backs off
    (transient_error)."""
    return status in TRANSIENT_STATUS


def transient_error(err: BaseException) -> bool:
    """A tick that failed on GitHub being briefly unwell, not on the train:
    a network failure or timeout, or a call() error with a 5xx, a secondary
    rate limit or a timeout in it. GraphQL answers a query that timed out
    with a 200 and "Something went wrong while executing your query. This
    may be the result of a timeout" (graphql). The loop never stops on these."""
    if isinstance(err, urllib.error.HTTPError):
        return err.code in TRANSIENT_STATUS
    if isinstance(err, (OSError, http.client.HTTPException)):
        return True
    text = str(err).lower()
    return bool(re.search(r": 5\d\d\b|secondary rate limit|timed out|result of a timeout|something went wrong while executing your query", text))


class NoRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, *args, **kwargs):
        return None


class GitHub:
    def __init__(self, token: str, repo: str):
        self.token, self.repo = token, repo
        self.permissions: dict = {}
        self.calls = 0
        # Rate limit per resource (core, graphql, ...) from the last response.
        self.limits: dict = {}
        self.check_cache: dict = {}  # check_key -> (monotonic time, runs)
        # Immutable suite identity, shared by REST and GraphQL check reads.
        self.base_suites: dict = {}  # REST id or GraphQL node id -> base head?
        self.suite_heads: dict = {}  # the same ids -> head repository (lowercase)
        # Heads whose required checks were read over REST (heads_check_runs).
        self.rest_check_heads = 0
        self.chains: dict = {}  # rollup head sha -> [(pr, member head)] or None
        self.listings: dict = {}  # (dev sha, app) -> migration file names
        # Job id -> its log, the newest LOG_CACHE_JOBS (job_logs).
        self.log_cache: dict = {}
        # Paths the last graphql() call could not read (its `optional`).
        self.unreadable: list = []
        # Runs failed_jobs saw produce a required check.
        self.required_run_ids: set = set()
        # (pull request, comment count) -> its bot comments older than the last 50.
        self.old_comments: dict = {}
        # pr -> (head_sha, queue_last) for solo-red pull requests whose
        # merge-group runs were already missing from the newest QUEUE_RUN_PAGES.
        self.solo_red_unread: dict = {}

    def request(self, method: str, path: str, body=None, raw: bool = False):
        """send(), with a retry of a call that is safe to repeat (idempotent:
        a GET, a GraphQL query, a label write, a PATCH) on a transient
        failure: a timeout or network error, or a 5xx. One such failure no longer fails a whole tick (8 Dec 2026:
        three ticks in a row each hit one read timeout, and the loop ended).
        A write that is not idempotent (a comment, a merge, a mutation) is
        sent once."""
        tries = READ_TRIES if idempotent(method, path, body) else 1
        for attempt in range(tries):
            last = attempt + 1 == tries
            try:
                status, out = self.send(method, path, body, raw)
            except (OSError, http.client.HTTPException) as err:
                if last:
                    raise
                print(f"::warning title=train retry::{method} {path[:80]}: {err}", flush=True)
            else:
                if last or not transient_answer(status, out):
                    return status, out
                print(f"::warning title=train retry::{method} {path[:80]}: {status}", flush=True)
            time.sleep(RETRY_BACKOFF_SECONDS * 2**attempt)
        raise AssertionError("unreachable")

    def send(self, method: str, path: str, body=None, raw: bool = False):
        """One HTTP call: (status, parsed JSON or text). Raises on a network
        failure; any HTTP status is returned."""
        url = (
            path
            if path.startswith("https://")
            else f"https://api.github.com/{path.lstrip('/')}"
        )
        req = urllib.request.Request(
            url,
            data=json.dumps(body).encode() if body is not None else None,
            method=method,
            headers={
                "Authorization": f"Bearer {self.token}",
                "Accept": "application/vnd.github+json",
                "X-GitHub-Api-Version": "2022-11-28",
                "User-Agent": "devflow-train",
            },
        )
        opener = urllib.request.build_opener(NoRedirect)
        self.calls += 1
        try:
            with opener.open(req, timeout=60) as resp:
                status, text = resp.status, resp.read().decode(errors="replace")
                self.note_limits(resp.headers)
        except urllib.error.HTTPError as err:
            status, text = err.code, err.read().decode(errors="replace")
            self.note_limits(err.headers)
            location = err.headers.get("Location") if err.headers else None
            if status == 302 and raw and location:
                # Job logs redirect to a signed URL that must not get our token.
                try:
                    with urllib.request.urlopen(location, timeout=60) as resp:
                        return resp.status, resp.read().decode(errors="replace")
                except urllib.error.HTTPError as redir_err:
                    return redir_err.code, redir_err.read().decode(errors="replace")
        if raw:
            return status, text
        try:
            return status, (json.loads(text) if text.strip() else None)
        except ValueError:  # a gateway error page; call() reports the status
            return status, text[:300]

    def note_limits(self, headers):
        remaining = headers.get("x-ratelimit-remaining") if headers else None
        if remaining is not None:
            self.limits[headers.get("x-ratelimit-resource") or "core"] = {
                "remaining": int(remaining),
                "reset": int(headers.get("x-ratelimit-reset") or 0),
            }

    def call(self, method: str, path: str, body=None, ok=(200, 201, 204)):
        status, out = self.request(method, path, body)
        if status not in ok:
            raise RuntimeError(f"{method} {path}: {status} {str(out)[:500]}")
        return out

    def graphql(self, query: str, optional: tuple = (), **variables):
        """The data of one query; any error raises, except a FORBIDDEN under
        an `optional` path prefix: that field reads as null, its path goes
        to self.unreadable, and the caller decides."""
        out = self.call("POST", "graphql", {"query": query, "variables": variables})
        self.unreadable, errors = [], []
        for err in out.get("errors") or []:
            path = tuple(err.get("path") or ())
            if err.get("type") == "FORBIDDEN" and any(path[: len(o)] == o for o in optional):
                self.unreadable.append(path)
                print(f"::warning title=train read::{'.'.join(map(str, path))} is not readable: {err.get('message')}", flush=True)
            else:
                errors.append(err)
        if errors or out.get("data") is None:
            raise RuntimeError(f"GraphQL errors: {errors or out.get('errors')}")
        return out["data"]

    def queue_settings(self) -> dict:
        """Dev's merge queue settings in the names plan() reads, from the
        branch rules API: GITHUB_TOKEN cannot read GraphQL's
        mergeQueue.configuration (FORBIDDEN). An unreadable answer or no
        merge_queue rule gives {}: no merge method, so the train pauses."""
        try:
            rules = self.call("GET", f"repos/{self.repo}/rules/branches/{BASE}?per_page=100")
        except WRITE_ERRORS as err:
            print(f"::warning title=train paused::dev's merge queue rule not read: {err}", flush=True)
            return {}
        rule = next(
            (r for r in rules if isinstance(r, dict) and r.get("type") == "merge_queue"), None
        ) if isinstance(rules, list) else None
        if rule is None:
            print("::warning title=train paused::dev's rules have no merge_queue rule", flush=True)
            return {}
        params = rule.get("parameters") or {}
        return {
            "mergeMethod": params.get("merge_method"),
            "maximumEntriesToBuild": params.get("max_entries_to_build"),
        }

    def required_checks(self) -> list:
        """Required checks on dev, readable with a read-only token."""
        branch = self.call("GET", f"repos/{self.repo}/branches/{BASE}")
        checks = (
            (branch.get("protection") or {}).get("required_status_checks") or {}
        ).get("checks") or []
        if not checks:
            raise RuntimeError(
                "dev reports no required checks; refusing to judge without them"
            )
        return checks

    def file_text(self, path: str) -> str | None:
        """A file on dev, or None if dev does not have it."""
        status, out = self.request(
            "GET", f"repos/{self.repo}/contents/{urllib.parse.quote(path)}?ref={BASE}"
        )
        if status == 404:
            return None
        if status != 200:
            raise RuntimeError(f"reading {path}: {status} {str(out)[:300]}")
        return base64.b64decode(out["content"]).decode()

    def base_red(self) -> list:
        """Open issues (not pull requests) with the base-red label."""
        out = self.call(
            "GET",
            f"repos/{self.repo}/issues?labels={BASE_RED_LABEL}&state=open&per_page=100",
        )
        return sorted(i["number"] for i in out if "pull_request" not in i)

    def pages(self, query: str, pick, first_after: str | None = None, capped: bool = False,
              **variables) -> list:
        """Every node of a paginated query from `first_after` on; `pick`
        finds the connection. Past MAX_PAGES it raises, unless `capped`:
        GitHub search returns at most 1,000 results, so a backlog of more
        approved pull requests than that must not stop every tick (the
        chaos campaign: at 1,000 a day every tick failed in gather). Then
        the first MAX_PAGES pages are the candidates, with a warning."""
        nodes, after = [], first_after
        for _ in range(MAX_PAGES):
            page = pick(self.graphql(query, after=after, **variables))
            nodes += page["nodes"]
            if not page["pageInfo"]["hasNextPage"]:
                return nodes
            after = page["pageInfo"]["endCursor"]
        if capped:
            print(f"::warning title=train candidates::more than {len(nodes)} candidates: the first"
                  f" {MAX_PAGES} pages ride this tick, oldest first", flush=True)
            return nodes
        raise RuntimeError(f"more than {MAX_PAGES} pages of {query[:60]}")

    def gather(self) -> dict:
        """Dev's tip, the queue, the open rollups and the candidates."""
        owner, name = self.repo.split("/")
        repo = self.graphql(
            queue_query(), optional=(("repository", "mergeQueue"),), owner=owner, name=name, after=None
        )["repository"]
        if self.unreadable:  # read as no queue: the train pauses
            repo["mergeQueue"] = None
        queue = repo.get("mergeQueue")
        if queue is not None:
            queue["configuration"] = self.queue_settings()
            # A backed-up queue holds more than one page of entries.
            first = queue["entries"]
            queue["entries"] = {"nodes": first["nodes"]}
            if first["pageInfo"]["hasNextPage"]:
                queue["entries"]["nodes"] += self.pages(
                    queue_query(),
                    lambda d: d["repository"]["mergeQueue"]["entries"],
                    owner=owner,
                    name=name,
                    first_after=first["pageInfo"]["endCursor"],
                )
        repo["rollups"] = {
            "nodes": self.pages(
                rollups_query(),
                lambda d: d["repository"]["pullRequests"],
                owner=owner,
                name=name,
            )
        }
        found = self.search_all(f"repo:{self.repo} {CANDIDATES}", SEARCH_EPOCH, time.time() + 86400)
        repo["admitted"] = {
            "nodes": [
                n
                for n in found
                if n.get("number")
                and not (n.get("headRefName") or "").startswith(BRANCH_PREFIX)
            ]
        }
        return {"repository": repo}

    def search_all(self, query: str, lo: float, hi: float, depth: int = 0) -> list:
        """Every candidate created in [lo, hi]: GitHub search returns at most
        SEARCH_CAP results for one query (at 1,000 pull requests a day, every
        tick failed in gather), so a window whose issueCount passes it is
        halved by creation time until each half fits. One query when the
        whole backlog fits, as before."""
        q = f"{query} {created_range(lo, hi)}"
        first = self.graphql(candidates_query(), q=q, after=None)["search"]
        if (first.get("issueCount") or 0) > SEARCH_CAP and hi - lo > 1 and depth < 30:
            mid = lo + (hi - lo) // 2
            return self.search_all(query, lo, mid, depth + 1) + self.search_all(query, mid + 1, hi, depth + 1)
        nodes = list(first["nodes"])
        if first["pageInfo"]["hasNextPage"]:
            nodes += self.pages(
                candidates_query(), lambda d: d["search"], first_after=first["pageInfo"]["endCursor"],
                capped=True, q=q,
            )
        return nodes

    def attach_members(self, data: dict):
        """Every member of an open rollup that the search did not return, read
        by number: one whose checks re-run or that lost its approval must be
        judged, not taken for gone. A closed one stays out (stale)."""
        repo = data["repository"]
        have = {n["number"] for n in repo["admitted"]["nodes"]}
        want = sorted(
            {pr for node in repo["rollups"]["nodes"] for pr, _ in node.get("_chain") or []}
            - have
        )
        owner, name = self.repo.split("/")
        for i in range(0, len(want), PAGE_SIZE):
            out = self.graphql(members_query(want[i : i + PAGE_SIZE]), owner=owner, name=name)
            for node in out["repository"].values():
                if node and node.get("state") == "OPEN":
                    repo["admitted"]["nodes"].append(node)

    def attach_dev_migrations(self, data: dict):
        """The migration file names on dev's tip of each app a candidate adds
        a migration to, read again only when dev moves."""
        repo = data["repository"]
        sha = ((repo.get("dev") or {}).get("target") or {}).get("oid") or BASE
        apps = {
            app
            for node in repo["admitted"]["nodes"]
            for app, _, _ in added_migrations((node.get("files") or {}).get("nodes", []))
        }
        self.listings = {k: v for k, v in self.listings.items() if k[0] == sha}
        for app in sorted(apps):
            if (sha, app) not in self.listings:
                status, out = self.request(
                    "GET",
                    f"repos/{self.repo}/contents/{urllib.parse.quote(app)}/migrations?ref={sha}",
                )
                if status not in (200, 404):
                    raise RuntimeError(f"listing {app}/migrations: {status} {str(out)[:300]}")
                self.listings[(sha, app)] = [
                    e["name"] for e in (out if status == 200 else []) if e.get("type") == "file"
                ]
        data["dev_migrations"] = {app: self.listings[(sha, app)] for app in apps}

    def head_runs(self, sha: str, event: str = "") -> list:
        """The Actions runs for this SHA, including runs from unrelated PRs."""
        query = f"event={event}&" if event else ""
        path = f"repos/{self.repo}/actions/runs?{query}head_sha={sha}&per_page=100"
        runs = []
        for page in range(1, 11):  # GitHub caps filtered listings at 1,000.
            batch = self.call("GET", f"{path}&page={page}")["workflow_runs"]
            runs.extend(batch)
            if len(batch) < 100:
                break
        return runs

    def identify_suites(self, sha: str, contexts: list) -> None:
        """Join checks to Actions runs by suite ID, not by SHA. A suite hosted
        here can execute for a fork head. Neither its app nor its hosting
        repository identifies the head repository.
        """
        suite_ids = {(c.get("checkSuite") or {}).get("id") for c in contexts}
        if any(k is not None and k not in self.base_suites for k in suite_ids):
            for run in self.head_runs(sha):
                if not (run.get("head_repository") or {}).get("full_name"):
                    continue  # Unknown is neither a verified base nor a verified fork.
                for field in ("check_suite_id", "check_suite_node_id"):
                    if run.get(field) is not None:
                        self.base_suites[run[field]] = base_head(run, self.repo)
                        self.suite_heads[run[field]] = run["head_repository"]["full_name"].lower()

    def trusted(self, suite_id, own: str | None = None) -> bool | None:
        """True for a base-repository suite or, judging a fork pull request,
        one of its own head repository (`own`); False for a verified suite of
        any other head; None for an unknown suite."""
        base = self.base_suites.get(suite_id)
        if base is None or base:
            return base
        return own is not None and self.suite_heads.get(suite_id) == own

    def base_check_runs(
        self, sha: str, contexts: list, required: list, own: str | None = None
    ) -> list:
        self.identify_suites(sha, contexts)
        wanted = {(req["context"], req["app_id"]) for req in required}
        runs = []
        for check in contexts:
            suite = check.get("checkSuite") or {}
            app = (suite.get("app") or {}).get("databaseId")
            if (check.get("name"), app) in wanted and self.trusted(suite.get("id"), own):
                runs.append(check)
        return runs

    def rest_checks(self, sha: str, query: str) -> list:
        path = f"repos/{self.repo}/commits/{sha}/check-runs?{query}&per_page=100"
        runs = []
        for page in range(1, MAX_PAGES + 1):
            out = self.call("GET", f"{path}&page={page}")
            for r in out["check_runs"]:
                runs.append(
                    {
                        "__typename": "CheckRun",
                        "name": r["name"],
                        "status": (r.get("status") or "").upper(),
                        "conclusion": (r.get("conclusion") or "").upper() or None,
                        "startedAt": r.get("started_at"),
                        "completedAt": r.get("completed_at"),
                        "checkSuite": {
                            "id": (r.get("check_suite") or {}).get("id"),
                            "app": {"databaseId": (r.get("app") or {}).get("id")},
                        },
                    }
                )
            if len(runs) >= out["total_count"]:
                return runs
            if not out["check_runs"]:
                break
        raise RuntimeError(f"incomplete check run listing for {sha}")

    def check_runs(self, sha: str, required: list, own: str | None = None) -> list:
        """Base-head runs of each required check on one commit, by name and app
        (and, judging a fork, its own head's: `own`)."""
        runs = []
        for req in required:
            name = urllib.parse.quote(req["context"])
            query = f"check_name={name}&app_id={req['app_id']}&filter=all"
            runs.extend(self.rest_checks(sha, query))
        return self.base_check_runs(sha, runs, required, own)

    def rest_rollup_contexts(self, sha: str) -> list:
        """The REST fallback for a non-green aggregate. Commit statuses are
        separate from check suites; never clear a real status with a fork check.
        """
        contexts = self.rest_checks(sha, "filter=latest")
        self.identify_suites(sha, contexts)
        suite_ids = (c["checkSuite"]["id"] for c in contexts)
        if not any(self.base_suites.get(key) is False for key in suite_ids):
            return contexts  # No fork check: the original aggregate stands.
        path = f"repos/{self.repo}/commits/{sha}/status?per_page=1"
        combined = self.call("GET", path)
        if combined["total_count"]:
            contexts.append(
                {"__typename": "StatusContext", "state": combined["state"].upper()}
            )
        return contexts

    def permission(self, login: str, now=time.monotonic) -> str:
        """A login's repository permission (admin, write, read or none), read
        again after CHECK_CACHE_SECONDS."""
        hit = self.permissions.get(login)
        if hit and now() - hit[0] < CHECK_CACHE_SECONDS:
            return hit[1]
        status, out = self.request(
            "GET",
            f"repos/{self.repo}/collaborators/{urllib.parse.quote(login)}/permission",
        )
        if status == 404:
            value = "none"
        elif status == 200:
            value = out.get("permission") or "none"
        else:
            raise RuntimeError(f"permission of {login}: {status} {str(out)[:300]}")
        self.permissions[login] = (now(), value)
        return value

    def attach_reviewer_permissions(self, data: dict):
        """Permissions of every devflow-review/v1 reviewer who is not the
        author: a verdict counts only from someone with write access."""
        for node in data["repository"]["admitted"]["nodes"]:
            author = bot_login((node.get("author") or {}).get("login")).lower()
            logins = {
                lower_login(r)
                for r in (node.get("reviews") or {}).get("nodes", [])
                if VERDICT_MARKER in (r.get("body") or "")
            } - {"", author}
            node["_permissions"] = {
                login: self.permission(login) for login in sorted(logins)
            }

    def attach_permissions(self, data: dict):
        """Permissions of every person who approved a member or rollup head:
        a person approves every member and every rollup."""
        repo = data["repository"]
        for node in repo["admitted"]["nodes"] + repo["rollups"]["nodes"]:
            author = bot_login((node.get("author") or {}).get("login"))
            reviews = (node.get("reviews") or {}).get("nodes", [])
            logins = human_approvers(reviews, node["headRefOid"], author)
            node.setdefault("_permissions", {}).update(
                {login: self.permission(login) for login in sorted(logins)}
            )

    def attach_chains(self, data: dict, train_login: str):
        """Each rollup's members from its merge commits on first parents
        (merge_chain), or None when a commit is not a member merge that
        GitHub signed for the train App. A head's chain never changes, so it
        is read once."""

        def get(path: str) -> dict:
            return self.call("GET", path)

        for node in data["repository"]["rollups"]["nodes"]:
            head = node["headRefOid"]
            if head not in self.chains:
                try:
                    base = merge_chain.landed_base(get, self.repo, BASE, head)
                    chain = merge_chain.members(
                        get, self.repo, base, head, author=train_login
                    )
                    self.chains[head] = list(reversed(chain))
                except merge_chain.NotAChain:
                    self.chains[head] = None
            node["_chain"] = self.chains[head]

    def attach_old_comments(self, data: dict):
        """Bot comments older than the last 50 (PR_FIELDS), read over REST
        only for a pull request with more: every train marker (solo, red,
        conflict, clash, adopted) is a comment, and one pushed out of the
        last 50 would let the train act on that head again. At most
        OLD_COMMENT_PAGES pages; a failed read keeps the last 50. Cached by
        (pull request, comment count): any new comment, the train's own
        marker included, changes the count and reads it again."""
        keep: dict = {}
        for node in data["repository"]["admitted"]["nodes"]:
            comments = node.get("comments") or {}
            nodes = comments.get("nodes") or []
            total = comments.get("totalCount") or 0
            if total <= len(nodes):
                continue
            key = (node["number"], total)
            if key in self.old_comments:
                keep[key] = self.old_comments[key]
                seen = {c.get("databaseId") for c in nodes}
                comments["nodes"] = [c for c in keep[key] if c.get("databaseId") not in seen] + nodes
                continue
            seen, older = {c.get("databaseId") for c in nodes}, []
            try:
                for page in range(1, OLD_COMMENT_PAGES + 1):
                    out = self.call(
                        "GET", f"repos/{self.repo}/issues/{node['number']}/comments?per_page=100&page={page}"
                    ) or []
                    older += [
                        {"databaseId": c.get("id"), "body": c.get("body") or "",
                         "author": {"__typename": (c.get("user") or {}).get("type") or "User",
                                    "login": bot_login((c.get("user") or {}).get("login"))}}
                        for c in out
                        if (c.get("user") or {}).get("type") == "Bot" and c.get("id") not in seen
                    ]
                    if len(out) < 100:
                        break
            except WRITE_ERRORS as err:
                print(f"::warning title=train comments #{node['number']}::older comments not read: {err}", flush=True)
                continue
            keep[key] = older
            comments["nodes"] = older + nodes
        self.old_comments = keep

    def attach_rename_sources(self, data: dict):
        """The old path of each renamed file, which GraphQL does not give: a
        rename out of a floor path is a floor hit."""
        for node in data["repository"]["admitted"]["nodes"]:
            files = (node.get("files") or {}).get("nodes", [])
            if not any(f.get("changeType") == "RENAMED" for f in files):
                continue
            previous = []
            for page in range(1, 31):  # GitHub lists at most 3,000 files
                out = self.call(
                    "GET",
                    f"repos/{self.repo}/pulls/{node['number']}/files?per_page=100&page={page}",
                )
                previous += [f["previous_filename"] for f in out if f.get("previous_filename")]
                if len(out) < 100:
                    break
            node["_previous_paths"] = previous

    def heads_check_runs(self, nodes: list, required: list) -> dict:
        """check_key -> every run of each required check on it, for each node,
        from its check rollup's contexts (CONTEXTS_BATCH heads a query, page
        by page). Read over REST (check_runs) instead: a head with no check
        rollup id, more than MAX_CONTEXT_PAGES pages, a skipped or absent
        required check (required_runs), or in a batch GitHub did not answer."""
        ids: dict = {}
        keys: dict = {}  # check_key -> (sha, own head repository)
        for node in nodes:
            ids.setdefault(node["headRefOid"], current_head_rollup(node).get("id"))
            keys[check_key(node)] = (node["headRefOid"], own_head(node))
        todo = {sha: None for sha, rid in ids.items() if rid}  # sha -> next cursor
        contexts: dict = {sha: [] for sha in todo}
        pages = dict.fromkeys(todo, 0)
        rest = {sha for sha, rid in ids.items() if not rid}
        while todo:
            batch = list(todo)[:CONTEXTS_BATCH]
            variables = {}
            for i, sha in enumerate(batch):
                variables[f"id{i}"], variables[f"after{i}"] = ids[sha], todo[sha]
            try:
                out = self.graphql(contexts_query(len(batch)), **variables)
            except WRITE_ERRORS as err:
                print(f"::warning title=train checks::{len(batch)} heads read over REST: {err}", flush=True)
                out = {}
            for i, sha in enumerate(batch):
                del todo[sha]
                page = (out.get(f"h{i}") or {}).get("contexts")
                pages[sha] += 1
                more = bool(page and page["pageInfo"]["hasNextPage"])
                if page is None or (more and pages[sha] >= MAX_CONTEXT_PAGES):
                    rest.add(sha)
                    continue
                contexts[sha] += page["nodes"]
                if more:
                    todo[sha] = page["pageInfo"]["endCursor"]
        runs = {}
        for key, (sha, own) in keys.items():
            found = None
            if sha not in rest:
                trusted = self.base_check_runs(sha, contexts[sha], required, own)
                found = required_runs(trusted, required)
            if found is None:
                self.rest_check_heads += 1
                found = self.check_runs(sha, required, own)
            runs[key] = found
        for node in nodes:
            sha = node["headRefOid"]
            state = current_head_rollup(node).get("state")
            if state in ("ERROR", "FAILURE", *ROLLUP_PENDING):
                if sha in rest:
                    contexts[sha] = self.rest_rollup_contexts(sha)
                    rest.remove(sha)
                own = own_head(node)
                node["_scoped_rollup_state"] = scoped_rollup_state(
                    state, contexts[sha], lambda suite, own=own: self.trusted(suite, own)
                )
        return runs

    def cached_checks(self, key, now=time.monotonic) -> list | None:
        """A member head's cached runs (by check_key), while fresh."""
        hit = self.check_cache.get(key)
        return hit[1] if hit and now() - hit[0] < CHECK_CACHE_SECONDS else None

    def member_check_runs(
        self,
        sha: str,
        required: list,
        now=time.monotonic,
        runs: list | None = None,
        own: str | None = None,
    ) -> list:
        """A member head's runs, from the cache while they are all green;
        else `runs` (already read) or a REST read. `own`: a fork's own head
        repository (own_head), part of the cache key."""
        key = (sha, own) if own else sha
        hit = self.cached_checks(key, now)
        if hit is not None:
            return hit
        if runs is None:
            runs = self.check_runs(sha, required, own)
        if all(v == "success" for v in check_states(runs, required).values()):
            self.check_cache[key] = (now(), runs)
        else:
            self.check_cache.pop(key, None)
        return runs

    def attach_checks(self, data: dict, required: list, cfg: Config):
        """Read checks for every rollup out of the queue (always fresh: a red
        one may be re-run), and for each candidate that every other rule lets
        ride or go alone. In the queue, neither a rollup's own checks nor its
        members' decide anything (rollup_action, stale_members): none read."""
        repo = data["repository"]
        riding, queued, fresh, cached = set(), set(), [], []
        for node in repo["rollups"]["nodes"]:
            members = {pr for pr, _ in node.get("_chain") or []}
            if node.get("isInMergeQueue"):
                queued |= members
                continue
            fresh.append(node)
            riding |= members
        heads = set()
        adopt = self.adoption_window(data, required, cfg)
        for node in repo["admitted"]["nodes"]:
            heads.add(check_key(node))
            if node["number"] in queued - riding:
                continue
            if node["number"] in riding:
                # Inside a rollup a member's red must drop it now: no cache.
                fresh.append(node)
            elif node["number"] in adopt or needs_checks(node, required, cfg):
                if head_rollup(node).get("state") == "SUCCESS":
                    cached.append(node)
                else:
                    # A cached required check cannot explain a non-green aggregate.
                    fresh.append(node)
        # One batched read for every head not served by the cache.
        misses = [n for n in cached if self.cached_checks(check_key(n)) is None]
        runs = self.heads_check_runs(fresh + misses, required)
        for node in fresh:
            node["_check_runs"] = runs[check_key(node)]
        for node in cached:
            node["_check_runs"] = self.member_check_runs(
                node["headRefOid"], required, runs=runs.get(check_key(node)), own=own_head(node)
            )
        for key in set(self.check_cache) - heads:
            del self.check_cache[key]

    @staticmethod
    def adoption_window(data: dict, required: list, cfg: Config) -> set:
        """The queued pull requests whose checks are read for adoption: back
        of the queue first, at most DEVFLOW_TRAIN_MAX_ADOPT_PER_TICK that
        every other rule lets ride, and none while every slot builds."""
        repo = data["repository"]
        building = sum(1 for n in repo["rollups"]["nodes"] if not n.get("isInMergeQueue"))
        if not cfg.adopt_queued or data.get("adopt_paused") or building >= cfg.max_rollups:
            return set()
        nodes = {n["number"]: n for n in repo["admitted"]["nodes"]}
        dev_sha = ((repo.get("dev") or {}).get("target") or {}).get("oid")
        window: set = set()
        candidates = [n for n, _ in adoptable(repo) if n in nodes]
        # Spend spare reads on ambiguous aggregates, not slots for green heads.
        candidates.sort(key=lambda n: rollup_state(nodes[n]) != "SUCCESS")
        for number in candidates:
            if len(window) >= cfg.max_adopt:
                break
            node = nodes.get(number)
            if node and adopt_conflicted(data, number, node.get("headRefOid"), dev_sha):
                continue
            if node and needs_checks(node, required, cfg, adopt=True):
                window.add(number)
        return window

    def failed_runs(self, rollup: dict, signal: str) -> list | None:
        """The workflow runs whose failure turned this rollup red. None for a
        queue red whose merge-group runs were not found: no evidence either
        way, never read as infra."""
        if signal == "checks":
            runs = [
                r
                for r in self.head_runs(rollup["head_sha"], "pull_request")
                if run_for_pr(r, self.repo, rollup.get("number"))
            ]
        else:
            # The group commit is not known here, so no head_sha filter: page
            # back, newest first, until the pull request's runs are found and
            # a page has none of them (its newest attempt is then whole).
            prefix = f"gh-readonly-queue/{BASE}/pr-{rollup['number']}-"
            runs = []
            for page in range(1, QUEUE_RUN_PAGES + 1):
                listed = self.call(
                    "GET", f"repos/{self.repo}/actions/runs?event=merge_group&per_page=100&page={page}"
                ).get("workflow_runs") or []
                hits = [
                    r
                    for r in listed
                    if base_head(r, self.repo)
                    and (r.get("head_branch") or "").startswith(prefix)
                ]
                runs += hits
                if len(listed) < 100 or (runs and not hits):
                    break
            if not runs:
                return None
            newest_at = max((r["created_at"] for r in runs), default=None)
            if newest_at:
                # Only the latest queue attempt: one head_sha, the newest group.
                sha = next(
                    r["head_sha"]
                    for r in runs
                    if r["created_at"] == newest_at
                )
                runs = [r for r in runs if r["head_sha"] == sha]
        # A cancelled or timed-out run turns its required check red too; a
        # retry that skipped it re-ran nothing and the red came back after
        # RETRY_WAIT_SECONDS. Only each workflow's newest run: an older one a
        # newer run superseded (cancel-in-progress on an edit) decides nothing.
        newest: dict = {}
        for r in runs:
            key = r.get("workflow_id") or r.get("path") or r.get("name")
            if key not in newest or (r.get("created_at") or "") > (newest[key].get("created_at") or ""):
                newest[key] = r
        keep = {id(r) for r in newest.values()}
        return [r for r in runs if id(r) in keep and r.get("conclusion") in RETRYABLE_RUN]

    def attach_ci_starts(self, data: dict, now: float):
        """data["ci_started"]: group commit -> epoch seconds of its earliest
        workflow run (None: no run yet). One read per commit and tick, only for
        entries AWAITING_CHECKS whose commit is already older than
        STUCK_MINUTES: a younger commit cannot be stuck. A failed read is
        None, so it never alerts."""
        started = data["ci_started"] = {}
        nodes = ((data["repository"].get("mergeQueue") or {}).get("entries") or {}).get("nodes", [])
        for entry in nodes:
            commit = entry.get("headCommit") or {}
            oid, made = commit.get("oid"), iso_seconds(commit.get("committedDate"))
            if entry.get("state") != "AWAITING_CHECKS" or not oid or oid in started:
                continue
            if made is None or now - made <= STUCK_MINUTES * 60:
                continue
            try:
                runs = self.call("GET", f"repos/{self.repo}/actions/runs?head_sha={oid}&per_page=100")
            except WRITE_ERRORS as err:
                print(f"::warning::CI start of group commit {oid[:12]} not read: {err}", flush=True)
                started[oid] = None
                continue
            stamps = [iso_seconds(r.get("created_at")) for r in runs.get("workflow_runs", [])]
            stamps = [t for t in stamps if t is not None]
            started[oid] = min(stamps) if stamps else None

    def stalled_checks(
        self, sha: str, now: float, since: float | None = None, number: int | None = None
    ) -> str | None:
        """stalled() for one rollup head; an unread listing is not stalled."""
        try:
            out = self.call("GET", f"repos/{self.repo}/actions/runs?head_sha={sha}&per_page=100")
        except WRITE_ERRORS as err:
            print(f"::warning title=train stalled check::{sha[:12]} not read: {err}", flush=True)
            return None
        runs = [
            r
            for r in (out or {}).get("workflow_runs") or []
            if not own_run(r) and run_for_pr(r, self.repo, number)
        ]
        return stalled(runs, now, since)

    def red_outside_required(self, sha: str, number: int) -> dict:
        """red_outside_required() for one rollup head, with each red job
        named '<workflow> / <job>' (`checks`) for the wait and the alert."""
        red = red_outside_required(
            [r for r in self.head_runs(sha) if run_for_pr(r, self.repo, number)]
        )
        red["checks"] = []
        for run in red["failed"]:
            jobs = self.call(
                "GET", f"repos/{self.repo}/actions/runs/{run['id']}/jobs?filter=latest&per_page=100"
            )["jobs"]
            names = [f"{run.get('name')} / {j['name']}" for j in jobs if j.get("conclusion") in RED_RUN]
            red["checks"] += names or [str(run.get("name") or run["id"])]
        return red

    def failed_jobs(self, runs: list, required: list) -> list:
        """[{id, name, workflow}] of the failed jobs, leaving out the required
        aggregates.

        Only runs that produce a required check count: another workflow's
        failure does not block the rollup, so it must not decide the retry.
        """
        aggregates = {r["context"] for r in required}
        out = []
        for run in runs:
            jobs = self.call(
                "GET",
                f"repos/{self.repo}/actions/runs/{run['id']}/jobs?filter=latest&per_page=100",
            )
            if not any(
                job["name"].split(" / ")[-1] in aggregates for job in jobs["jobs"]
            ):
                continue
            self.required_run_ids.add(run["id"])
            workflow = os.path.basename(run.get("path") or "")
            listed = list(jobs["jobs"])
            if chose_gce(listed):
                listed += self.gce_shard_jobs(run)
            out += [
                {"id": job["id"], "name": job["name"], "workflow": workflow}
                for job in listed
                if job.get("conclusion") == "failure"
                and job["name"].split(" / ")[-1] not in aggregates
            ]
        return out

    def gce_shard_jobs(self, run: dict) -> list:
        """The shard jobs of the GCE shard run for this queue run's attempt,
        without those whose pool runner was lost (gce_route.runner_lost).
        Not exactly one such run: a warning (never a silent miss) and none."""
        title = GCE_TITLE.format(run=run["id"], attempt=run.get("run_attempt") or 1)
        listing = self.call(
            "GET",
            f"repos/{self.repo}/actions/workflows/{GCE_WORKFLOW}/runs"
            f"?event=workflow_dispatch&head_sha={run.get('head_sha')}&per_page=100",
        )
        found = [
            r
            for r in (listing or {}).get("workflow_runs") or []
            if r.get("display_title") == title and base_head(r, self.repo)
        ]
        if len(found) != 1:
            print(
                f"::warning::queue run {run['id']} was routed to the GCE pool, but its"
                " GCE shard run was not found exactly once: shard failures there"
                " (if any) are not read"
            )
            return []
        jobs = self.call(
            "GET",
            f"repos/{self.repo}/actions/runs/{found[0]['id']}/jobs?filter=latest&per_page=100",
        )
        shards = [job for job in jobs["jobs"] if job["name"].startswith(GCE_SHARD_PREFIX)]
        # A preempted shard is never a failure here: it is counted on its own
        # line, as preempted (infra), and left out (devflow_tick.py, the same).
        preempted = [job for job in shards if gce_route.runner_lost(job)]
        if preempted:
            print(
                f"queue run {run['id']}: {len(preempted)} GCE shard job(s) preempted"
                " (pool runner lost): counted as preempted (infra), not as failures"
            )
        return [job for job in shards if not gce_route.runner_lost(job)]

    def job_logs(self, jobs: list) -> list:
        """Each job's whole log, without the echoed step scripts: the in-job
        retry can be far from the end (classify_failure reads only the tail
        for the infra signatures). A finished job's log never changes, so
        the newest LOG_CACHE_JOBS are kept until the tick ends (tick clears
        them): culprit_step reads the same logs again in the same tick."""
        logs = []
        for job in jobs:
            if job["id"] not in self.log_cache:
                status, text = self.request(
                    "GET", f"repos/{self.repo}/actions/jobs/{job['id']}/logs", raw=True
                )
                if status != 200:
                    logs.append("")
                    continue
                self.log_cache[job["id"]] = step_output(text)
                while len(self.log_cache) > LOG_CACHE_JOBS:
                    del self.log_cache[next(iter(self.log_cache))]
            logs.append(self.log_cache[job["id"]])
        return logs

    def failed_job_logs(self, runs: list, required: list) -> list:
        """Logs of the failed jobs, leaving out the required aggregates."""
        return self.job_logs(self.failed_jobs(runs, required))

    def dev_red_jobs(self, workflow: str, required: list) -> set:
        """The jobs that failed on dev's newest finished (passed or failed)
        push run of `workflow`'s suite, named as `workflow` names them.
        Empty when that run passed or dev has no finished run."""
        twin, prefix = DEV_TWINS.get(workflow, (workflow, ""))
        for page in range(1, DEV_PUSH_PAGES + 1):
            batch = (
                self.call(
                    "GET",
                    f"repos/{self.repo}/actions/workflows/{twin}/runs?event=push"
                    f"&branch={BASE}&status=completed&per_page=20&page={page}",
                ).get("workflow_runs")
                or []
            )
            done = [r for r in batch if r.get("conclusion") in ("success", "failure")]
            if done:
                newest = done[0]  # the listing is newest first
                if newest["conclusion"] == "success":
                    return set()
                return {
                    prefix + job["name"] for job in self.failed_jobs([newest], required)
                }
            if len(batch) < 20:
                break
        return set()


    def dev_red_jobs_at(self, workflow: str, required: list, at: float) -> set:
        """The jobs dev failed around `at`, named as `workflow` names them:
        those of dev's newest finished (passed or failed) push run created
        by `at`, and of its first finished one created after. A burst of
        merges cancels most dev push runs (8 Dec 2026: the commits that
        broke `plan` had only cancelled runs, the next finished one failed
        it), so the run after counts too. Runs with no creation time are
        skipped."""
        twin, prefix = DEV_TWINS.get(workflow, (workflow, ""))
        before = after = None
        for page in range(1, DEV_PUSH_PAGES + 1):
            batch = (
                self.call(
                    "GET",
                    f"repos/{self.repo}/actions/workflows/{twin}/runs?event=push"
                    f"&branch={BASE}&status=completed&per_page=20&page={page}",
                ).get("workflow_runs")
                or []
            )
            for run in batch:  # newest first
                made = iso_seconds(run.get("created_at"))
                if run.get("conclusion") not in ("success", "failure") or made is None:
                    continue
                if made > at:
                    after = run
                else:
                    before = run
                    break
            if before or len(batch) < 20:
                break
        jobs: set = set()
        for run in (before, after):
            if run and run["conclusion"] == "failure":
                jobs |= {prefix + job["name"] for job in self.failed_jobs([run], required)}
        return jobs


class Live:
    """The writes one tick makes. Only constructed in live mode."""

    def __init__(self, repo: str, app: GitHub, actions: GitHub, cfg: Config | None = None):
        self.repo, self.app, self.actions = repo, app, actions
        self.owner = repo.split("/")[0]
        self.cfg = cfg or Config()
        # (monotonic time, why) of the last dequeue GitHub refused: the loop
        # adopts nothing for ADOPT_PAUSE_SECONDS after it.
        self.adopt_refused: tuple | None = None
        # pr -> (head, dev commit) of an adopted pull request whose merge
        # into a rollup conflicted (adopt_conflicted).
        self.adopt_conflicts: dict = {}
        # pr -> (head, dev commit, unit) of a member the conflict check
        # deferred (deferred_conflict), and pr -> epoch seconds since its
        # queue entry has been UNMERGEABLE (track_unmergeable).
        self.conflict_deferred: dict = {}
        self.unmergeable: dict = {}
        # This tick's culprit records (culprit_step): a split rollup's
        # manifest id -> the prediction its halves carry, and a rollup
        # number -> the outcome its evicted member's comment records.
        self.culprit_halves: dict = {}
        self.culprit_outcomes: dict = {}
        # (pr, group commit) of each stuck queue entry already posted to
        # Slack (alert_stuck). A new loop run may post one once more.
        self.stuck_alerted: set = set()
        # The status issue's number, found or filed once per loop run.
        self.status_issue: int | None = None

    def adoption_paused(self) -> str | None:
        if self.adopt_refused and time.monotonic() - self.adopt_refused[0] < ADOPT_PAUSE_SECONDS:
            return self.adopt_refused[1]
        return None

    def fresh_queue_states(self, entries: list) -> dict:
        """pr -> (headRefOid, mergeQueueEntry.state or None) for `entries`."""
        owner, name = self.repo.split("/")
        fields = " ".join(
            f"pr{e['pr']}: pullRequest(number: {e['pr']}) {{ number headRefOid mergeQueueEntry {{ state }} }}"
            for e in entries
        )
        out = self.actions.graphql(REPO_VARS.format("", fields), owner=owner, name=name)
        return {
            n["number"]: (n.get("headRefOid"), (n.get("mergeQueueEntry") or {}).get("state"))
            for n in (out.get("repository") or {}).values()
            if n and "number" in n
        }

    def still_queued(self, entries: list) -> set:
        """The adopted pull requests still QUEUED at the head the plan read:
        the queue may have moved since the tick read it."""
        states = self.fresh_queue_states(entries)
        return {
            e["pr"]
            for e in entries
            if states.get(e["pr"]) == (e["head_sha"], "QUEUED")
        }

    def dequeue(self, entry: dict) -> bool:
        """Take one queued pull request out of the merge queue for a rollup.
        A refusal (the App may lack the permission) or a network failure
        pauses adoption and logs once; take_adopted decides the rest."""
        try:
            self.app.graphql(DEQUEUE, id=entry["id"])
            return True
        except WRITE_ERRORS as err:
            how = "refused" if isinstance(err, RuntimeError) else "failed"
            self.adopt_refused = (time.monotonic(), f"dequeue of #{entry['pr']} {how}: {str(err)[:300]}")
            print(f"::warning title=train adoption paused::{self.adopt_refused[1]}", flush=True)
            return False

    def take_adopted(self, out: dict, entries: list):
        """Take a batch's adopted pull requests out of the merge queue after
        open_rollup built the rollup from their heads (`out`). A kill at any
        point leaves each one in the queue or in the open rollup, and the next
        tick rebuilds a rollup with a queued member without it
        (stale_members). If one cannot be taken, the ones already taken go
        back to the queue first, then the rollup closes. If its state cannot
        be read, or one cannot be enqueued again, the rollup stays open for
        that rule."""
        number = out.get("opened")
        inside = [e for e in entries if number and e["pr"] in out.get("included", ())]
        for e in entries:
            if e not in inside:
                e["done"] = "left in the queue: " + (
                    "it conflicts with dev or its batch"
                    if e["pr"] in out.get("conflicts", ())
                    else "GitHub refused its merge into the rollup"
                    if e["pr"] in out.get("refused", ())
                    else "the rollup did not open"
                )
        if not inside:
            return
        try:  # the queue may have moved while the rollup was built
            fresh = self.still_queued(inside)
        except WRITE_ERRORS as err:
            print(f"::warning title=train adoption::queue not read again: {err}", flush=True)
            fresh = set()
        # One that left the queue or moved while the rollup was built: take
        # none, so no other loses its place in the queue.
        stuck = next((e for e in inside if e["pr"] not in fresh), None)
        taken, tried = [], False
        if stuck is None:
            for e in inside:
                if not self.dequeue(e):
                    stuck, tried = e, True
                    break
                taken.append(e)
        if stuck is not None:
            out_now: bool | None = False
            if tried:  # a timeout may have dequeued it after all
                try:
                    out_now = stuck["pr"] not in self.still_queued([stuck])
                except WRITE_ERRORS as err:
                    print(f"::warning title=train adoption::#{stuck['pr']} not read again: {err}", flush=True)
                    out_now = None
            if out_now is None:
                stuck["done"] = f"dequeue not confirmed: rollup #{number} stays open, rebuilt next tick if it is queued"
                for e in inside[len(taken) + 1:]:
                    e["done"] = f"left in the queue: rollup #{number} is rebuilt without it next tick"
            else:
                back = taken + ([stuck] if out_now else [])
                why = f"#{stuck['pr']} of its batch could not be taken out of the queue"
                # Back in the queue while the rollup still holds them, then
                # close: a kill in between leaves them queued.
                returned = True
                for e in back:
                    if self.give_back(e, why):
                        e["done"] = f"given back: {why}"
                    else:
                        returned = False
                        e["done"] = f"rollup #{number}: could not enqueue it again"
                for e in inside[len(back):]:
                    e["done"] = (
                        "left in the queue"
                        if e["pr"] in fresh
                        else "not taken: it left the queue or moved while the rollup was built"
                    )
                if not returned:
                    # Closing would leave it in neither place. The rollup
                    # stays open; a queued member makes the next tick rebuild it.
                    print(f"::warning title=train adoption::rollup #{number} stays open: a give-back failed", flush=True)
                    return
                try:
                    self.close(
                        {"number": number, "id": out.get("id"), "in_queue": False,
                         "branch": out.get("branch"), "head_sha": out.get("head_sha")},
                        f"Closed by the batch train: {why}. Its members ride a later rollup.",
                    )
                except WRITE_ERRORS as err:  # a queued member: the next tick rebuilds it
                    print(f"::warning title=train close #{number}::{err}", flush=True)
                return
        for e in taken:
            e["done"] = f"rollup #{number}"
            try:
                self.adopted(e, number)
            except WRITE_ERRORS as err:
                print(f"::warning title=train adopted #{e['pr']}::{err}", flush=True)

    def dequeue_from_rollup(self, rollup: dict, entries: list) -> bool:
        """Dequeue duplicate solo merge-queue entries for members already riding
        an open pre-queue rollup, without closing the rollup. Returns True only
        when every entry is confirmed absent or dequeued cleanly on its planned
        head; fails closed (returns False without dequeueing) if any member
        advanced out of QUEUED, moved head, or could not be read."""
        if self.adoption_paused():
            return False
        try:
            states = self.fresh_queue_states(entries)
        except WRITE_ERRORS as err:
            print(f"::warning title=train adoption::queue not read again: {err}", flush=True)
            return False
        to_dequeue = []
        for e in entries:
            fresh = states.get(e["pr"])
            if fresh is None:
                return False
            head_oid, state = fresh
            if head_oid != e["head_sha"]:
                return False
            if state is None:
                continue
            if state != "QUEUED":
                return False
            to_dequeue.append(e)
        all_ok = True
        for e in to_dequeue:
            if self.dequeue(e):
                e["done"] = f"rollup #{rollup['number']}"
                try:
                    self.adopted(e, rollup["number"])
                except WRITE_ERRORS as err:
                    print(f"::warning title=train adopted #{e['pr']}::{err}", flush=True)
            else:
                all_ok = False
        return all_ok

    def adopted(self, entry: dict, rollup: int):
        self.comment(
            entry["pr"],
            f"The batch train took this pull request out of the merge queue (it was at position"
            f" {entry['position']} of {entry['queue']}) and put it in rollup #{rollup} with other"
            " approved pull requests. One queue entry then lands them together, so the queue gets"
            " shorter for everyone. The rollup runs the full suite and enters the queue. If it goes"
            " red, the train re-runs it, then splits it to find the red member. Add `train:hold` to"
            " keep this pull request off the train. The train takes a head out of the queue only"
            f" once.\n\n<!-- devflow-train:adopted pr={entry['pr']} sha={entry['head_sha']} -->",
        )

    def give_back(self, entry: dict, why: str) -> bool:
        """Enqueue again an adopted pull request whose rollup is about to
        close; whether the enqueue worked. Never raises."""
        returned = True
        try:
            self.enqueue({"id": entry["id"], "head_sha": entry["head_sha"]})
            how = f"enqueued it again at `{entry['head_sha'][:12]}`, at the back of the queue"
        except WRITE_ERRORS as err:
            print(f"::warning title=train give back #{entry['pr']}::{err}", flush=True)
            returned = False
            how = "could not enqueue it again, so it stays in its rollup and rides the train"
        try:
            self.comment(
                entry["pr"],
                f"The batch train took this pull request out of the merge queue for a rollup, but"
                f" {why}. It {how}. The train takes a head out of the queue only once.\n\n"
                f"<!-- devflow-train:adopted pr={entry['pr']} sha={entry['head_sha']} -->",
            )
        except WRITE_ERRORS as err:
            print(f"::warning title=train give back #{entry['pr']}::{err}", flush=True)
        return returned

    def open_rollup(self, members: list, parent: str | None = None, infra_tries: int = 0) -> dict:
        """Branch from the dev tip, merge each member head server-side, open
        the rollup, unless conflicts leave a new batch below the minimum (a
        half of a split, `parent`, opens at any size). It never approves: a
        person or the approver App does, then execute enqueues."""
        fresh = self.fresh_members([m["number"] for m in members])
        if fresh is not None:
            # A hold label added, or a head pushed, since the tick read them.
            late = [m["number"] for m in members
                    if m["number"] in fresh and fresh[m["number"]] != (m["head_sha"], False)]
            if late:
                print(f"train: {late} held or moved since the tick read them: left out of the rollup", flush=True)
                members = [m for m in members if m["number"] not in late]
            if not members:
                return {"opened": None, "conflicts": [], "refused": []}
        base_sha = self.app.call("GET", f"repos/{self.repo}/branches/{BASE}")["commit"][
            "sha"
        ]
        manifest = new_manifest(base_sha, members, parent, infra_tries)
        if parent in self.culprit_halves:
            manifest["culprit"] = self.culprit_halves[parent]
        branch = BRANCH_PREFIX + manifest["id"]
        self.app.call(
            "POST",
            f"repos/{self.repo}/git/refs",
            {"ref": f"refs/heads/{branch}", "sha": base_sha},
        )
        head, included, conflicts, refused = base_sha, [], [], {}
        try:
            for member in manifest["members"]:
                status, out = self.app.request(
                    "POST",
                    f"repos/{self.repo}/merges",
                    {
                        "base": branch,
                        "head": member["head_sha"],
                        "commit_message": merge_message(member, self.owner),
                    },
                )
                if status == 201:
                    if not merge_chain.signed_by(out, self.cfg.train_login):
                        # merge_chain would read the rollup as pushed to and close
                        # it every tick, each time after a full CI run.
                        raise RuntimeError(
                            f"merge {out.get('sha')} of #{member['pr']} is not signed by"
                            f" {merge_chain.SIGNER} for {self.cfg.train_login}: no rollup opened"
                        )
                    head = out["sha"]
                    included.append(member)
                elif status == 409:
                    conflicts.append(member["pr"])
                elif status in REFUSED_MERGE and "rate limit" not in str(out).lower():
                    refused[member["pr"]] = f"GitHub refused the train's merge ({status}): goes alone"
                    print(
                        f"::warning title=train merge #{member['pr']}::{status} {str(out)[:300]}",
                        flush=True,
                    )
                elif status != 204:  # 204: already in dev, so nothing to land
                    raise RuntimeError(
                        f"merging #{member['pr']} into {branch}: {status} {str(out)[:300]}"
                    )
        except Exception:
            self.delete_branch(branch)
            raise
        views = {m["number"]: m for m in members}
        for pr in conflicts:
            if views[pr]["in_queue"]:
                # An adoptee is still queued: no train:conflict. It stays in
                # the queue and is not tried again on this head and dev.
                self.adopt_conflicts[pr] = (views[pr]["head_sha"], base_sha)
            else:
                self.conflict(views[pr], base_sha)
        for pr, why in refused.items():
            if views[pr]["in_queue"]:
                # Like a conflict: it stays queued, not tried again here.
                self.adopt_conflicts[pr] = (views[pr]["head_sha"], base_sha)
                continue
            # Alone, like an Alone exclusion: auto-merge and the solo marker
            # keep it off later batches on this head.
            try:
                self.solo(solo_entry(views[pr], why))
            except WRITE_ERRORS as err:
                print(f"::warning title=train solo #{pr}::{err}", flush=True)
        if len(refused) == len(manifest["members"]):
            # Maybe the App, not a pull request, is wrong: the tick fails and
            # the loop stops after MAX_FAILED_TICKS. Each member went alone
            # above, so a batch of real refusals does not come back; one held
            # for its full run has ci:full, and its re-run holds its checks.
            self.delete_branch(branch)
            raise RuntimeError(
                f"GitHub refused the train's merge of every member {sorted(refused)}: no rollup opened"
            )
        least = 1 if parent else max(1, min(self.cfg.min_batch, self.cfg.max_batch))
        if len(included) < least:
            # Too few to pay for a rollup's run: they re-batch next tick.
            self.delete_branch(branch)
            return {"opened": None, "conflicts": conflicts, "refused": sorted(refused)}
        manifest["members"], manifest["head_sha"] = included, head
        try:
            pr = self.app.call(
                "POST",
                f"repos/{self.repo}/pulls",
                {
                    "title": rollup_title(manifest),
                    "head": branch,
                    "base": BASE,
                    "body": render_manifest(manifest),
                },
            )
        except WRITE_ERRORS:
            # A timeout can come after GitHub opened it: unlabelled, no tick
            # would ever see it (rollups_query). Find it by its branch.
            self.close_orphan(branch, head)
            raise
        try:
            self.app.call(
                "POST",
                f"repos/{self.repo}/issues/{pr['number']}/labels",
                {"labels": [ROLLUP_LABEL]},
            )
        except WRITE_ERRORS:
            # No tick lists a rollup without the label (rollups_query): left
            # open it would run its CI and never close. Close it now.
            try:
                self.close(
                    {"number": pr["number"], "id": pr["node_id"], "in_queue": False,
                     "branch": branch, "head_sha": head},
                    "Closed: the batch train could not label this rollup. Its members re-batch.",
                )
            except WRITE_ERRORS as err:
                print(f"::warning title=train rollup #{pr['number']}::unlabelled and not closed: {err}", flush=True)
            raise
        if pr["head"]["sha"] != head:
            self.close(
                {
                    "number": pr["number"],
                    "id": pr["node_id"],
                    "in_queue": False,
                    "branch": branch,
                    "head_sha": pr["head"]["sha"],
                },
                "Closed: the branch moved while the train built it.",
            )
            raise RuntimeError(
                f"rollup #{pr['number']} head is {pr['head']['sha']}, built {head}"
            )
        for member in included:
            for label in (CONFLICT_LABEL, STALE_LABEL):
                self.unlabel(member["pr"], label)
        return {
            "opened": pr["number"],
            "id": pr["node_id"],
            "branch": branch,
            "head_sha": head,
            "conflicts": conflicts,
            "refused": sorted(refused),
            "included": [m["pr"] for m in included],
        }

    def close_orphan(self, branch: str, head: str):
        """Close the pull request a failed create may have opened on
        `branch`, and delete the branch. Best effort: a failure only warns."""
        try:
            found = self.app.call(
                "GET", f"repos/{self.repo}/pulls?head={self.owner}:{urllib.parse.quote(branch)}&state=open&per_page=5"
            ) or []
            for pr in found:
                self.close(
                    {"number": pr["number"], "id": pr.get("node_id"), "in_queue": False,
                     "branch": branch, "head_sha": head},
                    "Closed: the batch train could not finish opening this rollup. Its members re-batch.",
                )
            if not found:
                self.delete_branch(branch)
        except WRITE_ERRORS as err:
            print(f"::warning title=train rollup {branch}::a failed create was not cleaned up: {err}", flush=True)

    def fresh_members(self, numbers: list) -> dict | None:
        """pr -> (head, has a hold label), read now: the tick's read can be
        minutes old. None when it is not read (open_rollup then goes on as
        before: the next tick's stale_members still drops a held member)."""
        owner, name = self.repo.split("/")
        fields = " ".join(
            f"pr{n}: pullRequest(number: {n}) {{ headRefOid labels(first: 50) {{ nodes {{ name }} }} }}"
            for n in numbers
        )
        try:
            out = (self.actions.graphql(REPO_VARS.format("", fields), owner=owner, name=name) or {}).get("repository")
        except WRITE_ERRORS as err:
            print(f"::warning title=train members::not read again: {err}", flush=True)
            return None
        if not isinstance(out, dict):
            return None
        return {
            n: (node.get("headRefOid"), bool(labels_of(node) & set(HOLD_LABELS)))
            for n in numbers
            if (node := out.get(f"pr{n}"))
        }

    def delete_branch(self, branch: str):
        """A half-built rollup branch: a failed delete only warns, so the
        error that stopped the build is the one raised."""
        try:
            self.app.call("DELETE", f"repos/{self.repo}/git/refs/heads/{branch}")
        except WRITE_ERRORS as err:
            print(f"::warning title=train branch {branch}::not deleted: {err}", flush=True)

    def enqueue(self, rollup: dict):
        """Into the merge queue at the head the person approved and the checks
        passed on. Never auto-merge: with no queue that merges directly."""
        try:
            self.app.graphql(
                "mutation($id: ID!, $head: GitObjectID!) { enqueuePullRequest(input: "
                "{pullRequestId: $id, expectedHeadOid: $head}) { clientMutationId } }",
                id=rollup["id"],
                head=rollup["head_sha"],
            )
        except RuntimeError as err:
            # An earlier enqueue that timed out after GitHub took it: done.
            if not ALREADY_QUEUED.search(str(err)):
                raise
            print(f"::warning title=train enqueue::already in the queue: {err}", flush=True)

    def conflict(self, m: dict, base_sha: str):
        """train:conflict, and one marker comment per pull request (edited
        on the next conflict) naming the head and the dev commit."""
        self.label(m["number"], CONFLICT_LABEL)
        body = (
            f"The batch train could not merge this head onto dev `{base_sha[:12]}` with the rest"
            " of its batch (a merge conflict). It leaves the train until this branch or dev"
            " moves.\n\n"
            f"<!-- devflow-train:conflict pr={m['number']} sha={m['head_sha']} base={base_sha} -->"
        )
        if m.get("conflict_comment"):
            self.app.call(
                "PATCH",
                f"repos/{self.repo}/issues/comments/{m['conflict_comment']}",
                {"body": body},
            )
        else:
            self.comment(m["number"], body)

    def comment(self, number: int, body: str):
        self.app.call("POST", f"repos/{self.repo}/issues/{number}/comments", {"body": body})

    def write_manifest(self, rollup: dict, **changes):
        """Update the rollup's counters in its body; later writes this tick
        build on this one."""
        rollup["manifest"] = {**rollup["manifest"], **changes}
        self.app.call(
            "PATCH",
            f"repos/{self.repo}/pulls/{rollup['number']}",
            {"body": render_manifest(rollup["manifest"])},
        )

    def retry(self, rollup: dict, runs: list, failure: str):
        """Re-run the failed jobs of the rollup's own red head, once.
        `retried_at` keeps the old failure from counting (red_signal)."""
        self.write_manifest(
            rollup,
            retries=rollup["manifest"].get("retries", 0) + 1,
            retried="infra" if failure == "infra" else "flake",
            retried_at=time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()),
            removals_seen=rollup["removals"],
            removal_seen_at=rollup.get("last_removal_at") or "",
        )
        for run in runs:
            self.actions.call(
                "POST",
                f"repos/{self.repo}/actions/runs/{run['id']}/rerun-failed-jobs",
            )

    def alert_nonrequired(self, rollup: dict, names: str):
        """One comment on a rollup enqueued with a red check that is not required."""
        self.write_manifest(rollup, nonrequired_alerted=True, nonrequired_red=names)
        self.comment(
            rollup["number"],
            f"The batch train put this rollup in the merge queue with a red check that is not"
            f" required: {names}. GitHub needs only the required checks to land it. Please look"
            " at that check: it may be red on dev too.",
        )

    def requeue(self, rollup: dict):
        """A queue red, once: the next tick enqueues the same green head."""
        self.write_manifest(
            rollup,
            requeues=rollup["manifest"].get("requeues", 0) + 1,
            removals_seen=rollup["removals"],
            removal_seen_at=rollup.get("last_removal_at") or "",
        )

    def note_pass(self, rollup: dict, what: str):
        self.write_manifest(rollup, passed_on_retry=what)
        self.comment(
            rollup["number"],
            "Passed on retry: the failed jobs of this head passed when re-run"
            f" (the first red read as {what}).",
        )

    def ask_approval(self, rollup: dict):
        """Dispatch this workflow on dev for the approver App's job
        (approve-rollup), again every ASK_AGAIN_SECONDS while unapproved."""
        self.actions.call(
            "POST",
            f"repos/{self.repo}/actions/workflows/{WORKFLOW_FILE}/dispatches",
            {"ref": BASE, "inputs": {"rollup": str(rollup["number"])}},
        )
        self.write_manifest(
            rollup, approval_asked=time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())
        )

    def solo(self, entry: dict) -> str:
        """Send one pull request to the queue on its own: auto-merge with a
        merge commit by the train App at this head, once per head (the
        marker comment). First its head needs a green Backend CI run with
        the Metrics legs (full_run_gap); until then it gets the ci:full
        label and stays out of the queue."""
        try:
            gap, rerun = (None, None) if entry.get("fork") else self.full_run_gap(entry["head_sha"])
        except WRITE_ERRORS as err:
            # Unread is not full: no label, and the next tick reads again.
            print(f"::warning title=train full run #{entry['pr']}::{err}", flush=True)
            return f"waits: its Backend CI runs were not read ({err})"
        if gap:
            if entry.get("full_label"):
                if rerun is None:
                    return f"waits for a full Backend CI run ({gap}); ci:full is on"
                # The label workflow did not re-run it (it gave up, or the
                # label came first): re-run it once; its plan reads the label.
                try:
                    # As the label workflow's still_current: an old head's run
                    # shares the pull request's concurrency group, so re-running
                    # it would cancel the new head's run.
                    now = self.actions.call("GET", f"repos/{self.repo}/pulls/{entry['pr']}")
                    if ((now or {}).get("head") or {}).get("sha") != entry["head_sha"]:
                        return f"waits: the head moved since this tick read it ({gap})"
                    self.actions.call("POST", f"repos/{self.repo}/actions/runs/{rerun}/rerun", ok=(201,))
                except WRITE_ERRORS as err:
                    # Most often the label workflow re-ran it first.
                    print(f"::warning title=train full run #{entry['pr']}::{err}", flush=True)
                    return f"waits for a full Backend CI run ({gap}); re-run refused"
                return f"waits for a full Backend CI run ({gap}); re-ran it with ci:full on"
            # The App's label starts the label workflow; GITHUB_TOKEN's would not.
            self.label(entry["pr"], CI_FULL_LABEL)
            self.comment(
                entry["pr"],
                "The batch train sends this pull request to the merge queue on its own"
                f" ({entry['why']}). It meets no rollup, and merge groups run without the"
                " private package, so its head first needs a green Backend CI run of the"
                f" full suite, Metrics included ({gap}). The train added the `ci:full`"
                " label, which re-runs Backend CI with the full suite, and sends this pull"
                " request once that run passes. If no full run starts, re-run Backend CI"
                " by hand.",
            )
            return f"waits for a full Backend CI run ({gap}); ci:full added"
        try:
            self.app.graphql(
                "mutation($id: ID!, $head: GitObjectID!) { enablePullRequestAutoMerge(input: "
                "{pullRequestId: $id, expectedHeadOid: $head, mergeMethod: MERGE}) "
                "{ clientMutationId } }",
                id=entry["id"],
                head=entry["head_sha"],
            )
            how = "auto-merge on"
        except RuntimeError as err:
            # GitHub refuses auto-merge on a pull request that is already
            # clean; the merge queue still takes it at this head.
            print(f"::warning title=train auto-merge #{entry['pr']}::{err}", flush=True)
            self.enqueue({"id": entry["id"], "head_sha": entry["head_sha"]})
            how = "enqueued"
        self.comment(
            entry["pr"],
            f"The batch train sent this pull request to the merge queue on its own"
            f" ({entry['why']}): {how} at `{entry['head_sha'][:12]}`. It does this once per"
            f" head.\n\n<!-- devflow-train:solo pr={entry['pr']} sha={entry['head_sha']} -->",
        )
        return how

    def full_run_gap(self, head: str) -> tuple:
        """metrics_gap for this head, read over REST. A failed read raises."""

        def jobs_of(run: dict) -> list:
            jobs: list = []
            attempt = run.get("run_attempt") or 1
            for page in range(1, 11):
                out = self.actions.call(
                    "GET",
                    f"repos/{self.repo}/actions/runs/{run['id']}/attempts/{attempt}/jobs"
                    f"?per_page=100&page={page}",
                )
                batch = (out or {}).get("jobs") or []
                jobs += batch
                if len(batch) < 100:
                    break
            return jobs

        out = self.actions.call(
            "GET",
            f"repos/{self.repo}/actions/workflows/{BACKEND_CI_FILE}/runs"
            f"?event=pull_request&head_sha={head}&per_page=20",
        )
        runs = [r for r in (out or {}).get("workflow_runs") or [] if r.get("head_sha") == head]
        return metrics_gap(runs, jobs_of)

    def migration_clash(self, entry: dict):
        if entry["label"]:
            self.label(entry["pr"], CLASH_LABEL)
        if entry["comment"]:
            clashes = "\n".join(f"- `{c}`" for c in entry["clash"])
            self.comment(
                entry["pr"],
                "This pull request adds a migration whose number its app already has:\n\n"
                f"{clashes}\n\nTwo migrations with one number leave two leaves, and `migrate`"
                " fails. Renumber yours after the other one (and its dependency). The batch train"
                " and its auto-merge skip this pull request until then.\n\n"
                f"<!-- devflow-train:migration-clash pr={entry['pr']} sha={entry['head_sha']} -->",
            )

    def close(self, rollup: dict, why: str):
        if rollup["in_queue"]:
            try:
                self.app.graphql(DEQUEUE, id=rollup["id"])
            except RuntimeError as err:
                # It landed or left the queue since the tick read it: the
                # close goes on (comment, close, branch, runs).
                if not NOT_QUEUED.search(str(err)):
                    raise
                print(f"::warning title=train close #{rollup['number']}::already out of the queue: {err}", flush=True)
        self.app.call(
            "POST",
            f"repos/{self.repo}/issues/{rollup['number']}/comments",
            {"body": why},
        )
        self.app.call(
            "PATCH", f"repos/{self.repo}/pulls/{rollup['number']}", {"state": "closed"}
        )
        self.app.call(
            "DELETE",
            f"repos/{self.repo}/git/refs/heads/{rollup['branch']}",
            ok=(204, 422),
        )
        if rollup.get("head_sha"):
            self.cancel_runs(rollup["number"], rollup["head_sha"])

    def cancel_runs(self, number: int, sha: str):
        """Cancel the unfinished workflow runs on a closed rollup's head:
        closing a pull request stops none of them (237 job-hours ran after a
        close on 7 Dec 2026). The train's own runs are left alone. A failure
        only warns: the rollup is closed either way."""
        try:
            runs = self.actions.call(
                "GET", f"repos/{self.repo}/actions/runs?head_sha={sha}&per_page=100"
            )
        except WRITE_ERRORS as err:
            print(f"::warning title=train cancel #{number}::runs not read: {err}", flush=True)
            return
        for run in (runs or {}).get("workflow_runs") or []:
            if run.get("status") == "completed" or own_run(run):
                continue
            try:
                # 202: cancel requested; 409: it finished meanwhile.
                self.actions.call(
                    "POST", f"repos/{self.repo}/actions/runs/{run['id']}/cancel", ok=(202, 409)
                )
            except WRITE_ERRORS as err:
                print(f"::warning title=train cancel #{number}::run {run['id']}: {err}", flush=True)

    def hold(self, rollup: dict, jobs: list):
        """Mark a lone red rollup held in its manifest, once. It stays open,
        and its member is not marked red."""
        self.app.call(
            "PATCH",
            f"repos/{self.repo}/pulls/{rollup['number']}",
            {"body": render_manifest({**rollup["manifest"], "held": jobs})},
        )
        names = ", ".join(f"`{j['job']}` ({j['workflow']})" for j in jobs)
        self.app.call(
            "POST",
            f"repos/{self.repo}/issues/{rollup['number']}/comments",
            {
                "body": f"Held by the batch train: red on {names}, which dev's newest finished "
                "push run fails too, so the red may be the base's. Nothing is marked red. "
                "The train rebuilds this rollup once dev passes that job."
            },
        )

    def solo_red(self, pr: int, sha: str, runs: list):
        """train:red on a head the train sent alone that the merge queue
        removed for a red of its own: never sent again on this head."""
        self.label(pr, RED_LABEL)
        links = ", ".join(r["html_url"] for r in runs if r.get("html_url"))
        self.comment(
            pr,
            f"The batch train sent this pull request to the merge queue alone, and the queue removed it"
            f" for a red of its own (head `{sha[:12]}`). It is not sent again until a new head is pushed."
            f" Failing run: {links or 'see the merge queue'}.\n\n<!-- devflow-train:red pr={pr} sha={sha} -->",
        )

    def suspect(self, pr: int, sha: str, rollup: int, base_issues: list):
        """Record a singleton split child that went red while dev was red.

        No train:red label (dev may have caused the failure), only a hidden
        marker so this head goes to the merge queue alone once dev recovers
        instead of poisoning another large batch. Clears on a new head push."""
        refs = ", ".join(f"#{n}" for n in base_issues) or "dev"
        self.comment(
            pr,
            f"Rollup #{rollup} (isolated to this pull request at `{sha[:12]}`) was red while"
            f" the base was red ({refs}). It is not marked red, so it will go to the merge"
            " queue alone on this head once dev is fixed rather than re-entering a shared batch."
            f"\n\n<!-- devflow-train:suspect pr={pr} sha={sha} -->",
        )

    def evict(self, pr: int, sha: str, rollup: int, runs: list):
        self.label(pr, RED_LABEL)
        links = ", ".join(r["html_url"] for r in runs if r.get("html_url"))
        self.app.call(
            "POST",
            f"repos/{self.repo}/issues/{pr}/comments",
            {
                "body": f"The batch train saw this pull request red on its own in rollup #{rollup} "
                f"(head `{sha[:12]}`). It leaves the train until a new head is pushed. Failing run: "
                f"{links or f'see #{rollup}'}.\n\n<!-- devflow-train:red pr={pr} sha={sha} -->"
                + (
                    "\n" + culprit_marker(self.culprit_outcomes[rollup])
                    if rollup in self.culprit_outcomes
                    else ""
                )
            },
        )

    def alert_stuck(self, entries: list):
        """One Slack line per stuck queue entry (stuck_entries), once per
        entry and group commit, only with DEVFLOW_HEARTBEAT=live. Alert only:
        a person decides whether to remove it. A failed post only warns."""
        url = os.environ.get("SLACK_WEBHOOK_URL")
        if os.environ.get("DEVFLOW_HEARTBEAT") != "live" or not url:
            return
        for entry in entries:
            key = (entry["pr"], entry["oid"])
            if key in self.stuck_alerted:
                continue
            self.stuck_alerted.add(key)
            try:
                post_slack(
                    url,
                    f":hourglass: merge queue: #{entry['pr']} has waited {entry['minutes']} min"
                    f" for its checks since its group commit `{(entry['oid'] or '')[:12]}`."
                    f" A run may have failed to start. https://github.com/{self.repo}/pull/{entry['pr']}",
                )
            except (*WRITE_ERRORS, ValueError) as err:
                print(f"::warning::stuck alert #{entry['pr']} not posted: {err}", flush=True)

    def publish_status(self, body: str) -> bool:
        """Write the loop's status record: one write (the issue body) per
        call, with GITHUB_TOKEN (the live job's issues: write). The issue is
        found by STATUS_LABEL, open or closed, once per loop run, and filed
        only if there is none. A failure only warns: the train goes on."""
        try:
            if self.status_issue is None:
                self.status_issue = self.find_status_issue(body)
            else:
                self.actions.call(
                    "PATCH", f"repos/{self.repo}/issues/{self.status_issue}", {"body": body}
                )
            return True
        except (*WRITE_ERRORS, KeyError, TypeError) as err:
            print(f"::warning title=train status::not published: {err}", flush=True)
            self.status_issue = None  # deleted or moved: find or file it again
            return False

    def find_status_issue(self, body: str) -> int:
        """The status issue's number, its body now `body`; files it (and its
        label, as the breaker does) if there is none."""
        found = self.actions.call(
            "GET",
            f"repos/{self.repo}/issues?labels={urllib.parse.quote(STATUS_LABEL)}&state=all&per_page=20",
        )
        issues = sorted(i["number"] for i in found or () if "pull_request" not in i)
        if issues:
            self.actions.call("PATCH", f"repos/{self.repo}/issues/{issues[0]}", {"body": body})
            return issues[0]
        try:
            self.actions.call(
                "POST",
                f"repos/{self.repo}/labels",
                {"name": STATUS_LABEL, "color": "0e8a16", "description": "The batch train's live status"},
            )
        except WRITE_ERRORS:
            pass  # the label exists
        made = self.actions.call(
            "POST",
            f"repos/{self.repo}/issues",
            {"title": STATUS_TITLE, "labels": [STATUS_LABEL], "body": body},
        )
        return made["number"]

    def queue_groups(self) -> set | None:
        """Every queue entry's group commit, read now (the tick's read can be
        minutes old). None when the queue is not read whole: no queue, a
        FORBIDDEN or failed read, or more pages than QUEUE_OID_PAGES."""
        owner, name = self.repo.split("/")
        query = REPO_VARS.format(
            ", $after: String",
            f'mergeQueue(branch: "{BASE}") {{ entries(first: 100, after: $after) '
            + PAGE.format("headCommit { oid }")
            + " }",
        )
        groups, after = set(), None
        try:
            for _ in range(QUEUE_OID_PAGES):
                queue = (self.actions.graphql(query, owner=owner, name=name, after=after).get("repository") or {}).get("mergeQueue")
                if queue is None or queue.get("entries") is None:
                    return None
                page = queue["entries"]
                groups |= {(e.get("headCommit") or {}).get("oid") for e in page["nodes"]} - {None}
                if not page["pageInfo"]["hasNextPage"]:
                    return groups
                after = page["pageInfo"]["endCursor"]
        except (*WRITE_ERRORS, KeyError, TypeError, AttributeError) as err:
            print(f"::warning title=train stale runs::queue not read, nothing cancelled: {err}", flush=True)
            return None
        return None

    def cancel_stale_queue_runs(self, now: float) -> int:
        """Cancel the stale merge_group runs (stale_queue_runs); returns how
        many were asked to cancel. Fails open: an unread queue or listing
        cancels nothing, and a failed cancel only warns."""
        groups = self.queue_groups()
        if groups is None:
            return 0
        cutoff = time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(now - STALE_RUN_MINUTES * 60))
        runs = []
        try:
            for status in ("queued", "in_progress"):
                # Only runs older than the cutoff, page by page: live groups'
                # runs come first (newest first) and can fill a page.
                for page in range(1, STALE_RUN_PAGES + 1):
                    batch = (self.actions.call(
                        "GET",
                        f"repos/{self.repo}/actions/runs?event=merge_group&status={status}"
                        f"&created=%3C{cutoff}&per_page=100&page={page}",
                    ) or {}).get("workflow_runs") or []
                    runs += batch
                    if len(batch) < 100:
                        break
        except WRITE_ERRORS as err:
            print(f"::warning title=train stale runs::runs not read, nothing cancelled: {err}", flush=True)
            return 0
        stale = stale_queue_runs(runs, groups, now)
        done = 0
        for run in stale:
            try:
                # 202: cancel requested; 409: it finished meanwhile.
                self.actions.call("POST", f"repos/{self.repo}/actions/runs/{run['id']}/cancel", ok=(202, 409))
                done += 1
            except WRITE_ERRORS as err:
                print(f"::warning title=train stale runs::run {run['id']}: {err}", flush=True)
        if done:
            print(f"train: cancelled {done} stale merge_group run(s): no queue entry builds their commit", flush=True)
        return done

    def label(self, pr: int, name: str):
        self.app.call(
            "POST", f"repos/{self.repo}/issues/{pr}/labels", {"labels": [name]}
        )

    def unlabel(self, pr: int, name: str):
        self.app.call(
            "DELETE",
            f"repos/{self.repo}/issues/{pr}/labels/{urllib.parse.quote(name)}",
            ok=(200, 204, 404),
        )


def execute(result: dict, live: Live, red_runs: dict):
    """Carry out a plan. Rollup actions first, so freed members re-batch."""
    members, rollups = result["_members"], result["_rollups"]
    live.alert_stuck(result.get("stuck") or [])
    # One rollup's failed write must not stop the other rollups or the
    # batches. Its members stay out of this tick's batches, and the tick
    # still fails at the end, so the loop's failure count holds.
    failed: list = []
    unsettled: set = set()
    open_split_halves = {
        (r["manifest"].get("parent"), frozenset(m["pr"] for m in r["manifest"]["members"]))
        for r in rollups.values()
        if r["manifest"].get("parent")
    }
    for act in result["rollup_actions"]:
        rollup = rollups[act["rollup"]]
        kind = act["action"]
        try:
            if act.get("dequeue_members"):
                if not live.dequeue_from_rollup(rollup, act["dequeue_members"]) and kind == "enqueue":
                    continue
            if kind == "enqueue":
                if act.get("why"):
                    print(f"train: rollup #{rollup['number']}: {act['why']}", flush=True)
                live.enqueue(rollup)
                if act.get("nonrequired_alert"):
                    live.alert_nonrequired(rollup, act["nonrequired_alert"])
            elif kind == "retry":
                live.retry(rollup, red_runs.get(rollup["number"], []), act["failure"])
            elif kind == "requeue":
                live.requeue(rollup)
            elif kind == "rebuild":
                for pr in act["drop"]:
                    # No train:stale on a member still in the merge queue: an
                    # adoptee the train never took out, or one a person enqueued.
                    if pr in members and not members[pr]["in_queue"]:
                        live.label(pr, STALE_LABEL)
                live.close(
                    rollup,
                    f"Closed by the batch train: rebuilding{': ' + act['why'] if act.get('why') else ''}."
                    f" Dropped: {act['drop'] or 'none'}.",
                )
            elif kind == "hold" and act.get("new"):
                live.hold(rollup, act["jobs"])
            elif kind == "close-red":
                if act.get("suspect"):
                    s = act["suspect"]
                    if s["pr"] in members:
                        try:
                            live.suspect(s["pr"], s["sha"], rollup["number"], result["paused_by"])
                        except WRITE_ERRORS as err:
                            print(f"::warning title=train suspect #{s['pr']}::{err}", flush=True)
                live.close(
                    rollup,
                    f"Closed by the batch train: red ({act['signal']}) while the base is red "
                    f"({', '.join(f'#{n}' for n in result['paused_by'])}). Nothing is split "
                    "or marked red; the members re-batch once dev is fixed.",
                )
            elif kind == "release":
                # A person took it out: the members stay off the train until a
                # person removes train:hold.
                for member in rollup["manifest"]["members"]:
                    if member["pr"] in members:
                        live.label(member["pr"], HOLD_LABEL)
                live.close(
                    rollup,
                    f"Closed by the batch train: removed from the queue by a person. Its members "
                    f"have {HOLD_LABEL}; remove it to let the train take one again.",
                )
            elif kind == "park":
                # Infra INFRA_TRIES times down to one member: a person decides.
                if act["pr"] in members:
                    live.label(act["pr"], HOLD_LABEL)
                live.close(
                    rollup,
                    f"Closed by the batch train: #{act['pr']} is alone and still red on infra"
                    f" ({act['why']}). It is not marked red: it has {HOLD_LABEL}; remove it to let the train"
                    " take it again.",
                )
            elif kind == "split":
                parent_id = rollup["manifest"]["id"]
                for half in act["halves"]:
                    key = (parent_id, frozenset(half))
                    if key in open_split_halves:
                        continue
                    chosen = [members[pr] for pr in half if pr in members]
                    if chosen:
                        live.open_rollup(
                            chosen,
                            parent=parent_id,
                            infra_tries=act.get("infra_tries", 0),
                        )
                        open_split_halves.add(key)
                live.close(
                    rollup,
                    f"Closed by the batch train: red ({act['signal']}), split into {act['halves']}.",
                )
            elif kind == "evict":
                live.evict(
                    act["pr"],
                    act["sha"],
                    rollup["number"],
                    red_runs.get(rollup["number"], []),
                )
                live.close(
                    rollup, f"Closed by the batch train: #{act['pr']} is red on its own."
                )
            if act.get("passed_on_retry"):
                live.note_pass(rollup, act["passed_on_retry"])
            if act.get("ask_approval"):
                try:
                    live.ask_approval(rollup)
                except RuntimeError as err:  # a person can still approve; ask again next tick
                    print(f"::warning title=train approval #{rollup['number']}::{err}", flush=True)
        except WRITE_ERRORS as err:
            failed.append(f"rollup #{rollup['number']} ({kind}): {err}")
            print(f"::error title=train rollup #{rollup['number']}::{kind} failed: {err}", flush=True)
            unsettled |= {m["pr"] for m in rollup["manifest"]["members"]}
    for change in result["label_changes"]:
        live.unlabel(change["pr"], change["remove"])
    # One pull request's failed write must not stop the others or the batches.
    for entry in result["migration_clashes"]:
        try:
            live.migration_clash(entry)
        except RuntimeError as err:
            print(f"::warning title=train migration clash #{entry['pr']}::{err}", flush=True)
    for entry in result.get("solo_red") or ():
        try:
            live.solo_red(entry["pr"], entry["sha"], entry["runs"])
        except WRITE_ERRORS as err:
            print(f"::warning title=train solo red #{entry['pr']}::{err}", flush=True)
    for entry in result["solo"]:
        try:
            entry["done"] = live.solo(entry)
        except RuntimeError as err:
            entry["done"] = f"failed: {err}"
            print(f"::warning title=train solo #{entry['pr']}::{err}", flush=True)
    adopt = {e["pr"]: e for e in result.get("adopt") or ()}
    fresh: set = set()
    if adopt and not live.adoption_paused():
        try:
            fresh = live.still_queued(list(adopt.values()))
        except WRITE_ERRORS as err:
            print(f"::warning title=train adoption::queue not read again, nothing adopted: {err}", flush=True)
    for batch in result["batches"]:
        # Build the rollup from the adoptees' heads first, take them out of
        # the queue after (take_adopted): no order of failure leaves one
        # outside both the queue and a rollup.
        chosen, entries = [], []
        for pr in batch:
            if pr in unsettled:
                continue
            if pr in adopt:
                if pr not in fresh or live.adoption_paused():
                    adopt[pr]["done"] = "left in the queue"
                    continue
                entries.append(adopt[pr])
            chosen.append(members[pr])
        out = live.open_rollup(chosen) if chosen else {}
        if entries:
            live.take_adopted(out, entries)
    if failed:
        raise RuntimeError("; ".join(failed))


def summary(result: dict) -> str:
    lines = [
        f"## Batch train ({result['mode']})",
        f"- Paused by base-red issues: {result['paused_by'] or 'none'}",
        f"- Merge queue on dev: {'none (paused)' if result.get('no_queue') else 'yes'}",
        f"- Queue merge method: {result.get('queue_method')}"
        + ("" if result.get("no_queue") or result.get("queue_method") == "MERGE" else " (paused: not MERGE)"),
        f"- Queue entries: {result['queue_entries']}; free train slots: {result['train_slots']}"
        f" (rollups building: {result.get('rollups_building')}, in the queue: {result.get('rollups_queued')})",
        f"- Why: {result.get('slots_why')}",
        f"- Queue entries (position, pull request, state): {result.get('queue_states') or 'none'}",
        f"- Eligible in order: {result['eligible'] or 'none'}",
        f"- Planned batches: {result['batches'] or 'none'}",
        f"- Adoption from the merge queue: {result.get('adoption')}",
        f"- Stale merge_group runs cancelled: {result.get('stale_queue_runs_cancelled', 'not run')}",
    ]
    lines += [
        f"- #{a['pr']} adopted from the queue (position {a['position']}): {a.get('done') or 'planned'}"
        for a in result.get("adopt") or ()
    ]
    lines += [
        f"- #{s['pr']} goes to the queue alone ({s['why']}): {s.get('done') or 'planned'}"
        for s in result["solo"]
    ]
    lines += [
        f"- #{c['pr']} migration number taken: {'; '.join(c['clash'])}"
        for c in result["migration_clashes"]
    ]
    lines += [
        f"- Queue entry #{s['pr']} has waited {s['minutes']} min for its checks since its group commit"
        for s in result.get("stuck") or ()
    ]
    for a in result["rollup_actions"]:
        lines.append(
            f"- Rollup #{a['rollup']}: {a['action']} {a.get('drop') or a.get('halves') or ''}"
            + (f" ({a['why']})" if a.get("why") else "")
        )
        if a.get("passed_on_retry"):
            lines.append(f"- Rollup #{a['rollup']}: passed on retry ({a['passed_on_retry']})")
    lines += [
        f"- Rollup #{n}: culprit predicted {named(c)} ({c['confidence']})"
        + (", tested alone first" if c.get("first") and "actual" not in c else "")
        + (f", isolated #{c['actual']}: {'right' if c['hit'] else 'wrong'}" if "actual" in c else "")
        for n, c in sorted((result.get("culprit") or {}).items())
    ]
    lines += [
        f"- #{pr} excluded: {why}" for pr, why in sorted(result["excluded"].items())
    ]
    return "\n".join(lines) + "\n"


def run_url() -> str:
    return "{}/{}/actions/runs/{}".format(
        os.environ.get("GITHUB_SERVER_URL", "https://github.com"),
        os.environ.get("GITHUB_REPOSITORY", ""),
        os.environ.get("GITHUB_RUN_ID", ""),
    )


def stamp(epoch: float) -> str:
    """UTC, and IST for the people who read it."""
    return time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(epoch)) + time.strftime(
        " (%H:%M IST)", time.gmtime(epoch + 5.5 * 3600)
    )


def status_body(text: str, now: float, next_by: float | None = None) -> str:
    """The status issue's body: when, which run, when the next tick is due,
    then `text` in a code block. In a code block a pull request number is no
    link, so the edits add no cross-reference to each pull request named."""
    head = [f"Updated {stamp(now)} by {run_url()}"]
    if next_by is not None:
        head.append(
            f"Next tick due by {stamp(next_by)}. No update by then: the loop is slow,"
            " stuck or stopped."
        )
    body = text.replace("```", "'" * 3)
    room = STATUS_LIMIT - sum(len(h) for h in head) - 100
    if len(body) > room:
        body = body[:room] + "\n... (cut: an issue body has a size limit)"
    return "\n\n".join(head) + "\n\n```text\n" + body + "\n```\n"


def backoff_seconds(limits: dict, now: float, floor: int) -> float:
    """How long to wait for a rate limit reset: 0 while every resource has
    more than `floor` calls left."""
    waits = [
        max(0.0, lim["reset"] - now + 5)
        for lim in limits.values()
        if lim["remaining"] < floor
    ]
    return max(waits, default=0.0)


def run_breaker(api, file_trips: bool) -> set:
    """One base-health breaker pass (devflow_tick.py) over the queue, dev and
    rollup runs; returns the numbers of the issues it filed. It writes only
    when file_trips, else it logs. A failed pass is logged and files nothing:
    the open base-red issues still pause the train."""
    now = datetime.now(UTC)
    try:
        runs, failures, jobs = devflow_tick.collect_queue(api, now, breaker_only=True)
        tripped, new = devflow_tick.run_breaker(
            api, now, runs, failures, jobs, dry=not file_trips
        )
    except (OSError, http.client.HTTPException, ValueError, KeyError) as err:
        print(f"::warning::base-health breaker not run: {err}", flush=True)
        return set()
    for b in tripped:
        print(devflow_tick.breaker_line(b), flush=True)
    return {b["issue"] for b in new if b.get("issue")}


def attach(reader: GitHub, data: dict, required: list, cfg: Config):
    """Everything plan() reads beyond the GraphQL pages, members first."""
    reader.attach_chains(data, cfg.train_login)
    reader.attach_members(data)
    reader.attach_old_comments(data)
    reader.attach_rename_sources(data)
    reader.attach_reviewer_permissions(data)
    reader.attach_permissions(data)
    reader.attach_checks(data, required, cfg)


APPROVAL_BODY = (
    "Approved automatically: a batch train rollup. Each commit is a merge that GitHub made"
    " and signed for the train App, of a member head approved on that head, with no other"
    " change. It still lands only through the merge queue and its required checks."
)


def approve_rollup(reader: GitHub, approver: GitHub, required: list, cfg: Config, number: int) -> str:
    """The approver App's approval of one rollup head, only if the train
    would carry it: its chain is merges GitHub signed for the train App
    (merge_chain), and every member is open, on that head, approved and
    held by nothing (stale_members). Its own checks do not matter here: the
    queue tests the union before anything lands."""
    if not cfg.auto_approve or not cfg.approver:
        return "DEVFLOW_TRAIN_AUTO_APPROVE is not true or DEVFLOW_APPROVER_BOT is unset: nothing approved"
    data = reader.gather()
    repo = data["repository"]
    repo["rollups"]["nodes"] = [n for n in repo["rollups"]["nodes"] if n["number"] == number]
    if not repo["rollups"]["nodes"]:
        return f"#{number} is not an open rollup: nothing approved"
    repo["admitted"]["nodes"] = []
    attach(reader, data, required, cfg)
    rollup = rollup_view(repo["rollups"]["nodes"][0], cfg, required)
    if rollup is None:
        return f"#{number} is not the train's own rollup: nothing approved"
    live = {
        m["number"]: m
        for m in (member_view(n, required, cfg.train_login) for n in repo["admitted"]["nodes"])
    }
    if not rollup["chain_ok"] or rollup["head_sha"] != rollup["manifest"].get("head_sha"):
        return f"#{number}: its head is not the chain the train built: nothing approved"
    # In the queue its members' checks are not read (attach_checks).
    stale = stale_members(rollup["manifest"], live, cfg, rollup["in_queue"])
    if stale:
        return f"#{number}: members {stale} no longer qualify: nothing approved"
    if rollup["app_approved"]:
        return f"#{number}: already approved on this head"
    approver.call(
        "POST",
        f"repos/{reader.repo}/pulls/{number}/reviews",
        {"commit_id": rollup["head_sha"], "event": "APPROVE", "body": APPROVAL_BODY},
    )
    return f"#{number}: approved {rollup['head_sha']}"


def tick(
    reader: GitHub,
    required: list,
    cfg: Config,
    live: Live | None,
    breaker=None,
    file_trips: bool = False,
) -> dict:
    """breaker: a devflow_tick.Api for the base-health breaker, or None."""
    before = (
        reader.calls,
        live.app.calls if live else 0,
        reader.rest_check_heads,
        getattr(breaker, "request_count", 0) if breaker else 0,
    )
    read_at = time.time()
    data = reader.gather()
    # Judge queue age against the queue read time (read_at), not minutes later
    # after breaker/check reads, so a slow tick never fires UNMERGEABLE_SECONDS
    # on a rollup's first sighting.
    if not data.get("now"):
        data["now"] = read_at
    data["adopt_paused"] = live.adoption_paused() if live else None
    data["adopt_conflicts"] = dict(live.adopt_conflicts) if live else {}
    if cfg.adopt_queued and data["adopt_paused"]:
        print(f"::warning title=train adoption paused::{data['adopt_paused']}", flush=True)
    filed = run_breaker(breaker, file_trips) if breaker else set()
    # The listing may not show an issue filed a moment ago.
    data["base_red"] = sorted(set(reader.base_red()) | filed)
    attach(reader, data, required, cfg)
    red_jobs: dict = {}  # rollup number -> its failed jobs (culprit_step)
    reader.attach_dev_migrations(data)
    reader.attach_ci_starts(data, data.get("now") or time.time())
    red_runs, failures, dev_red, on_dev = {}, {}, {}, {}
    dev_red_then, then_dev = {}, {}

    def shared(jobs: list) -> list:
        """The jobs dev's newest finished push run also fails, read once a
        tick per workflow."""
        for job in jobs:
            if job["workflow"] not in on_dev:
                on_dev[job["workflow"]] = reader.dev_red_jobs(job["workflow"], required)
        return [j for j in jobs if j["job"] in on_dev[j["workflow"]]]

    def shared_then(jobs: list, at: float) -> list:
        """The jobs dev also failed when a red run started (dev_red_jobs_at),
        read once a tick per workflow and start."""
        for job in jobs:
            key = (job["workflow"], at)
            if key not in then_dev:
                then_dev[key] = reader.dev_red_jobs_at(job["workflow"], required, at)
        return [j for j in jobs if j["job"] in then_dev[(j["workflow"], at)]]

    data["nonrequired_red"] = {}
    data["stalled"] = {}
    for node in data["repository"]["rollups"]["nodes"]:
        rollup = rollup_view(node, cfg, required)
        if rollup and not rollup["in_queue"] and stalled_candidate(rollup):
            why = reader.stalled_checks(
                rollup["head_sha"],
                data.get("now") or time.time(),
                iso_seconds(checks_done_at(head_contexts(node), required)),
                rollup["number"],
            )
            if why:
                data["stalled"][rollup["number"]] = why
        if (
            rollup
            and not rollup["in_queue"]
            and rollup["rollup_state"] in ("FAILURE", "ERROR")
            and all(v == "success" for v in rollup["checks"].values())
        ):
            # Read even while the base is red: a green rollup still enqueues.
            data["nonrequired_red"][rollup["number"]] = reader.red_outside_required(
                rollup["head_sha"], rollup["number"]
            )
        if not rollup or data["base_red"]:
            continue
        number, manifest = rollup["number"], rollup["manifest"]
        if manifest.get("held"):
            # Only dev decides now; its own red was read when it was held.
            dev_red[number] = shared(manifest["held"])
            continue
        signal = red_signal(rollup)
        if not signal:
            continue
        # A queue red with no run found reads as no failed run, as before.
        runs = reader.failed_runs(rollup, signal) or []
        jobs = reader.failed_jobs(runs, required)
        # Only runs that make a required check are re-run or count: a
        # cancelled run of another workflow blames and retries nothing.
        runs = [r for r in runs if r.get("conclusion") == "failure" or r["id"] in reader.required_run_ids]
        red_runs[number] = runs
        red_jobs[number] = jobs
        failures[number] = classify_failure(reader.job_logs(jobs), cfg.signatures)
        if failures[number] != "test" and any(r.get("conclusion") in ("cancelled", "timed_out") for r in runs):
            # A lost runner or a timeout: its jobs read as cancelled, not
            # failed, so the logs show nothing. Not a member's red.
            failures[number] = "infra"
        named = [{"workflow": j["workflow"], "job": j["name"]} for j in jobs]
        step = on_red(manifest, failures[number], signal)["action"]
        if step == "evict":
            dev_red[number] = shared(named)
        # A red that dev had too when the run started is the base's, if dev
        # passes those jobs now (rollup_action rebuilds it).
        starts = [t for t in (iso_seconds(r.get("created_at")) for r in runs) if t is not None]
        if starts and step in ("retry", "split", "evict"):
            dev_red_then[number] = shared_then(named, min(starts))
            if dev_red_then[number] and number not in dev_red:
                dev_red[number] = shared(named)
    # A head sent alone that the queue removed red: its own merge-group
    # logs say infra (send it again) or a red of its own (train:red).
    data["solo_red"] = {}
    solo_cache = getattr(reader, "solo_red_unread", None)
    seen_unread: dict = {}
    for node in data["repository"]["admitted"]["nodes"]:
        if "devflow-train:solo" not in str((node.get("comments") or {}).get("nodes")):
            continue
        m = member_view(node, required, cfg.train_login)
        if (solo_retry(m) or ("",))[0] != "classify":
            continue
        solo_key = (m["head_sha"], m.get("queue_last"))
        if isinstance(solo_cache, dict) and solo_cache.get(m["number"]) == solo_key:
            data["solo_red"][m["number"]] = {"class": "unread", "runs": []}
            seen_unread[m["number"]] = solo_key
            continue
        try:
            runs = reader.failed_runs({"number": m["number"], "head_sha": m["head_sha"]}, "queue")
            if runs is None:
                # No evidence: not infra, so not sent again (plan: a person
                # decides).
                print(f"::warning title=train solo #{m['number']}::its merge-group runs were not found"
                      f" in the newest {QUEUE_RUN_PAGES * 100}", flush=True)
                data["solo_red"][m["number"]] = {"class": "unread", "runs": []}
                seen_unread[m["number"]] = solo_key
                continue
            jobs = reader.failed_jobs(runs, required)
            runs = [r for r in runs if r.get("conclusion") == "failure" or r["id"] in reader.required_run_ids]
            cls = classify_failure(reader.job_logs(jobs), cfg.signatures)
        except WRITE_ERRORS as err:
            print(f"::warning title=train solo #{m['number']}::queue logs not read: {err}", flush=True)
            continue
        if cls != "test" and (not jobs or any(r.get("conclusion") in ("cancelled", "timed_out") for r in runs)):
            cls = "infra"  # nothing of its own failed: a lost runner, a timeout
        data["solo_red"][m["number"]] = {"class": cls, "runs": runs}
    if isinstance(solo_cache, dict):
        solo_cache.clear()
        solo_cache.update(seen_unread)
    if live and cfg.conflict_check != "off":
        entries = ((data["repository"].get("mergeQueue") or {}).get("entries") or {}).get("nodes", [])
        live.unmergeable = track_unmergeable(live.unmergeable, entries, data["now"])
        data["unmergeable_since"] = dict(live.unmergeable)
        dev_sha = ((data["repository"].get("dev") or {}).get("target") or {}).get("oid")
        # A deferral holds only on the dev, the queue and the open rollups
        # it was made against: the unit it conflicted with may leave
        # without landing.
        key = (dev_sha, units_key(data["repository"]))
        live.conflict_deferred = {
            pr: seen for pr, seen in live.conflict_deferred.items() if (seen[1], seen[3]) == key
        }
        data["conflict_deferred"] = dict(live.conflict_deferred) if cfg.conflict_check == "on" else {}
    result = plan(data, required, cfg, failures, dev_red, dev_red_then)
    result["failures"] = failures
    if not result["train_slots"]:
        print(f"train slots: {result['slots_why']}", flush=True)
    if cfg.conflict_check != "off" and result["batches"]:
        found = check_conflicts(result, data["repository"], cfg)
        if found:
            result["conflict_check"] = {k: found[k] for k in ("mode", "deferred", "dropped")}
            if live and cfg.conflict_check == "on":
                units = units_key(data["repository"])
                for pr, unit in found["deferred"].items():
                    head = result["_members"][pr]["head_sha"]
                    live.conflict_deferred[pr] = (head, result["dev_sha"], unit, units)
    if cfg.culprit_mode != "off":
        result["culprit"] = culprit_step(result, failures, red_jobs, reader, live, cfg)
    reader.log_cache.clear()  # each tick reads its logs again, as before
    if live:
        execute(result, live, red_runs)
        result["stale_queue_runs_cancelled"] = live.cancel_stale_queue_runs(time.time())
    result["api"] = {
        "calls": reader.calls - before[0],
        "app_calls": (live.app.calls - before[1]) if live else 0,
        "breaker_calls": (getattr(breaker, "request_count", 0) - before[3]) if breaker else 0,
        "cached_heads": len(reader.check_cache),
        # Heads whose required checks this tick read over REST, not GraphQL.
        "rest_check_heads": reader.rest_check_heads - before[2],
        "limits": reader.limits,
        "app_limits": live.app.limits if live else {},
    }
    return result


# --- The App token --------------------------------------------------------------

# Mint a new installation token when the current one has less than this left.
TOKEN_MARGIN_SECONDS = 600


def b64url(data: bytes) -> str:
    return base64.urlsafe_b64encode(data).rstrip(b"=").decode()


def openssl_sign(data: bytes, key: str) -> bytes:
    """RS256 over data (the stdlib has no RSA). The key sits in a 0600 file
    only for the call."""
    fd, path = tempfile.mkstemp(dir=os.environ.get("RUNNER_TEMP"))
    try:
        with os.fdopen(fd, "w") as out:
            out.write(key)
        done = subprocess.run(
            ["openssl", "dgst", "-sha256", "-sign", path],
            input=data,
            check=False,
            capture_output=True,
        )
    finally:
        os.unlink(path)
    if done.returncode:
        raise RuntimeError(
            f"openssl could not sign the App JWT (exit {done.returncode})"
        )
    return done.stdout


class AppToken:
    """The train App's installation token for this repository only."""

    def __init__(
        self,
        app_id: str,
        key: str,
        repo: str,
        sign=openssl_sign,
        client=None,
        now=time.time,
    ):
        self.app_id, self.key, self.repo = app_id, key, repo
        self.sign, self.now = sign, now
        self.client = client or GitHub
        self.token, self.expires = None, 0.0
        self.minted = 0

    def jwt(self) -> str:
        now = int(self.now())
        head = b64url(json.dumps({"alg": "RS256", "typ": "JWT"}).encode())
        # iat 60 s back for clock drift; GitHub caps exp at 10 minutes.
        body = b64url(
            json.dumps(
                {"iat": now - 60, "exp": now + 540, "iss": str(self.app_id)}
            ).encode()
        )
        return f"{head}.{body}.{b64url(self.sign(f'{head}.{body}'.encode(), self.key))}"

    def get(self) -> str:
        if self.token and self.expires - self.now() > TOKEN_MARGIN_SECONDS:
            return self.token
        app = self.client(self.jwt(), self.repo)
        install = app.call("GET", f"repos/{self.repo}/installation")
        out = app.call(
            "POST",
            f"app/installations/{install['id']}/access_tokens",
            {"repositories": [self.repo.split("/")[1]]},
        )
        print(f"::add-mask::{out['token']}", flush=True)
        self.token = out["token"]
        self.expires = calendar.timegm(
            time.strptime(out["expires_at"], "%Y-%m-%dT%H:%M:%SZ")
        )
        self.minted += 1
        return self.token

    def revoke(self):
        if self.token:
            self.client(self.token, self.repo).request("DELETE", "installation/token")
            self.token = None


def keep_looping(now: float, deadline: float, interval: float) -> bool:
    """Tick again unless the next tick passes the deadline. The loop never
    stops for being idle: an approval or a green check starts no run, so the
    loop is the heartbeat (the workflow dispatches the next run on dev)."""
    return now + interval <= deadline


def post_slack(url: str, text: str) -> None:
    req = urllib.request.Request(
        url,
        data=json.dumps({"text": text}).encode(),
        headers={"Content-Type": "application/json"},
    )
    urllib.request.urlopen(req, timeout=30).read()


def alert_crash(err: Exception) -> None:
    """One Slack line when a live run exits on an error. Only with
    DEVFLOW_HEARTBEAT=live; the post never hides the error itself."""
    url = os.environ.get("SLACK_WEBHOOK_URL")
    if os.environ.get("DEVFLOW_HEARTBEAT") != "live" or not url:
        return
    run = run_url()
    detail = " ".join(f"{type(err).__name__}: {err}".split())[:300]
    try:
        post_slack(url, f":rotating_light: batch train stopped: {detail} {run}")
    except (OSError, ValueError) as post_err:
        print(f"::warning::crash alert not posted: {post_err}", flush=True)


def parse_args(argv=None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    sub = parser.add_subparsers(dest="cmd", required=True)
    tick_cmd = sub.add_parser("tick")
    tick_cmd.add_argument("--mode", choices=["dark", "live"], default="dark")
    tick_cmd.add_argument(
        "--loop-minutes",
        type=float,
        default=0,
        help="keep ticking up to this long, busy or idle (0: one tick)",
    )
    tick_cmd.add_argument("--interval", type=float, default=90)
    approve = sub.add_parser("approve-rollup")
    approve.add_argument("--pr", type=int, required=True)
    parity = sub.add_parser("parity")
    parity.add_argument("--candidate", required=True)
    parity.add_argument("--landed", required=True)
    report = sub.add_parser("culprit-report", help="culprit predictions against bisection")
    report.add_argument("--days", type=float, default=7)
    backtest = sub.add_parser("culprit-backtest", help="the culprit rule over past splits")
    backtest.add_argument("--since", required=True, help="ISO date or time, UTC")
    backtest.add_argument("--budget", type=int, default=600, help="REST reads at most (about)")
    return parser.parse_args(argv)


def main(argv=None) -> int:
    args = parse_args(argv)
    try:
        return run_cmd(args)
    except Exception as err:
        if args.cmd == "tick" and args.mode == "live":
            alert_crash(err)
        raise


def run_cmd(args: argparse.Namespace) -> int:
    repo = os.environ["REPO"]
    reader = GitHub(os.environ["GH_TOKEN"], repo)
    if args.cmd == "parity":
        ok = tree_parity(
            reader.call("GET", f"repos/{repo}/git/commits/{args.candidate}"),
            reader.call("GET", f"repos/{repo}/git/commits/{args.landed}"),
        )
        print(
            json.dumps(
                {"candidate": args.candidate, "landed": args.landed, "tree_parity": ok}
            )
        )
        return 0 if ok else 1
    if args.cmd == "culprit-report":
        report = culprit_report(reader, Config().train_login, args.days)
        print(json.dumps(report, indent=2, sort_keys=True))
        return 0
    if args.cmd == "culprit-backtest":
        left = reader.call("GET", "rate_limit")["resources"]["core"]["remaining"]
        if left < args.budget + RATE_FLOOR:
            raise RuntimeError(f"{left} REST calls left: below the budget {args.budget} plus {RATE_FLOOR}")
        report = culprit_backtest(
            reader,
            Config().train_login,
            args.since,
            reader.required_checks(),
            parse_signatures(reader.file_text(SIGNATURES_FILE)),
            args.budget,
        )
        print(json.dumps(report, indent=2, sort_keys=True))
        return 0

    def load() -> tuple:
        """Policy from dev: read again every CONFIG_SECONDS, so a change to
        CODEOWNERS or the required checks reaches a long loop."""
        cfg = Config(
            high_globs=parse_high_globs(reader.file_text(POLICY_FILE)),
            signatures=parse_signatures(reader.file_text(SIGNATURES_FILE)),
            codeowners=reader.file_text(CODEOWNERS_FILE) or "",
        )
        return time.monotonic(), cfg, reader.required_checks()

    loaded, cfg, required = load()
    if args.cmd == "approve-rollup":
        approver = GitHub(os.environ["APPROVER_TOKEN"], repo)
        print(approve_rollup(reader, approver, required, cfg, args.pr), flush=True)
        return 0
    minter = live = None
    if args.mode == "live":
        minter = AppToken(
            os.environ["TRAIN_APP_ID"], os.environ["TRAIN_APP_PRIVATE_KEY"], repo
        )
        live = Live(repo, GitHub(minter.get(), repo), reader, cfg)
    # The breaker runs on live ticks with GH_TOKEN, as github-actions[bot]
    # like its other runs, so its own closes stay its own.
    breaker = None
    if live and devflow_tick:
        breaker = devflow_tick.Api(repo, os.environ["GH_TOKEN"])
    elif live:
        print("::warning::devflow_tick.py not found: no base-health breaker")
    file_trips = os.environ.get("DEVFLOW_HEARTBEAT") == "live"
    start = time.monotonic()
    deadline = start + args.loop_minutes * 60
    failed = hard = 0
    if live:
        # The first tick can take minutes and prints nothing until it ends.
        live.publish_status(status_body("The loop started; its first tick is running.", time.time()))
    try:
        while True:
            began = time.time()
            try:
                # The reload and the token are reads too: inside the try.
                if time.monotonic() - loaded > CONFIG_SECONDS:
                    loaded, cfg, required = load()
                    if live:
                        live.cfg = cfg
                if minter:
                    live.app.token = minter.get()
                result = tick(reader, required, cfg, live, breaker, file_trips)
                failed = hard = 0
            except (RuntimeError, OSError, http.client.HTTPException) as err:
                # State lives in GitHub, so the next tick starts clean. A run
                # of failures that are not transient (a refusal, a bug) stops
                # and shows it; GitHub being unwell never ends the loop: it
                # waits longer each time and ticks again (8 Dec 2026, run
                # 48072608338 ended on three read timeouts in a row).
                # Only failures that are not transient count toward the
                # stop: two timeouts and then a refusal are one strike.
                failed += 1
                print(f"::error title=train tick failed ({failed})::{err}", flush=True)
                passing = transient_error(err)
                hard += not passing
                stops = not args.loop_minutes or hard >= MAX_FAILED_TICKS
                wait = min(args.interval * 2 ** min(failed - 1, 3), TRANSIENT_WAIT_SECONDS)
                if live:
                    live.publish_status(status_body(
                        f"Tick failed ({failed} in a row, {hard} not transient; "
                        + ("transient: the loop goes on" if passing else f"the loop stops at {MAX_FAILED_TICKS}")
                        + f"){': stopped' if stops else ''}: {err}",
                        time.time(),
                        None if stops else time.time() + wait,
                    ))
                if stops:
                    raise
                if not keep_looping(time.monotonic(), deadline, wait):
                    return 0
                time.sleep(wait)
                continue
            if live:
                more = keep_looping(time.monotonic(), deadline, args.interval)
                live.publish_status(status_body(
                    f"Tick took {time.time() - began:.0f} s."
                    + ("" if more else " The loop ended here; the next run starts it again.")
                    + "\n" + summary({**result, "mode": args.mode}),
                    time.time(),
                    time.time() + args.interval if more else None,
                ))
            result["mode"] = args.mode
            result["loop"] = {
                "minutes": round((time.monotonic() - start) / 60, 1),
                "app_tokens_minted": minter.minted if minter else 0,
            }
            public = {k: v for k, v in result.items() if not k.startswith("_")}
            print(json.dumps(public, indent=2, sort_keys=True), flush=True)
            if os.environ.get("GITHUB_STEP_SUMMARY"):
                # The latest tick only: 220 ticks appended pass GitHub's 1 MiB
                # summary limit. Every tick's JSON stays in the log.
                with open(os.environ["GITHUB_STEP_SUMMARY"], "w") as out:
                    out.write(summary(result))
            if not keep_looping(time.monotonic(), deadline, args.interval):
                return 0
            limits = {**reader.limits}
            if live:
                limits.update({f"app {k}": v for k, v in live.app.limits.items()})
            wait = backoff_seconds(limits, time.time(), RATE_FLOOR)
            if wait:
                print(
                    f"rate limit below {RATE_FLOOR}: waiting {wait:.0f} s", flush=True
                )
            time.sleep(
                min(max(args.interval, wait), max(0.0, deadline - time.monotonic()))
            )
    finally:
        if minter:
            minter.revoke()


if __name__ == "__main__":
    sys.exit(main())
