"""Route the backend merge-queue shards to the GCE runner pool, and watch them.

One subcommand per job, each with its own REST call cap (CALL_CAPS):

  route     backend-queue-ci.yml "Route backend shards" (exactly contents:
            read, actions: write, used for this one dispatch, and
            pull-requests: read, granted because fork_check reads pulls/N,
            which GitHub may refuse without it (always on a private
            repository); the canary confirms the read, and a refused read
            only keeps every group hosted). The job runs this script from
            the landed dev tip (merge_group.base_ref, sparse .github/scripts,
            no credentials), never from the group's own head or from
            base_sha: dispatch "Backend GCE shards"
            (backend-queue-gce.yml) onto this merge group's queue branch, but
            only when GCE_MAX_CONCURRENT can hold a whole group, the
            repository's GITHUB_TOKEN quota can pay for one, the spot
            preemption rate of the trailing 24 hours is not above
            GCE_PREEMPT_KILL_PCT (the preemption ledger, below), and every
            pull request in the group comes from TRUSTED_REPO itself, never
            a fork (fork_check, fail-closed; see "Residual", below: it is not
            a guarantee against a group that edits the merge-queue
            workflow files).
  relay     backend-queue-gce.yml "relay" (actions: read): wait until the
            parent merge group's plan job has passed and its GCE watchdog is
            waiting for this run.
  capacity  backend-queue-gce.yml "relay": take the group only when its shard
            count fits the pool's free capacity (GCE_MAX_CONCURRENT minus one
            whole group for every other GCE run that has not finished).
  watch     backend-ci.yml "GCE shards" (read-only): THE decision, "gce"
            (every shard job has a runner) or "hosted". The job publishes it
            as a step that runs only for "gce" (MARKER_STEP), so other runs
            and the ops tooling can read it from the jobs listing.
  pickup    backend-queue-gce.yml "pickup" (actions: write, on its own run):
            decides nothing itself. It follows the watchdog: when that chose
            hosted it cancels its own run. Its only own deadline is for a
            watchdog that has not even started (or cannot be read): while
            the watchdog runs, pickup waits for its verdict.
  result    backend-ci.yml "GCE shard results" (read-only): every planned
            shard's outcome in the GCE run, read until that run has ended, and
            the hosted rerun matrix: the shards whose GCE runner was proven
            lost (spot preemption, runner_lost()).
  ledger    backend-ci.yml "GCE shard results", pool leg only: add this
            group's routed and preempted shard counts to the preemption
            ledger artifact, and print the rate per day.

REST budget (README, "API budget"). Two figures, both pinned by
test_gce_route.py:
  group_call_budget()         the routing jobs: this script's subcommands,
            each capped (its Api counts its calls and refuses one past its
            cap, BudgetSpent, and the job then ends with its safe answer),
            plus ACTION_CALLS, the relay's one actions/download-artifact
            copy: a structural bound (one artifact by name from one known
            run: one listing, one download), not a cap.
  routed_group_call_budget()  the WHOLE routed group, 61 or fewer (50 before
            route's fork check, FORK_CHECK_CALLS, added 11): everything
            it spends that a hosted group does not, the routing jobs plus
            FOLLOW_ON_CALLS: the one actions/download-artifact copy of the GCE
            run's merged records for collection, made by backend-ci.yml's
            gce-records job (structural, as the relay's) and
            terminal parity's one read of this run's listings after a hosted
            rerun (a cap: check_collected_ids.py counts it, one try per page,
            never a retry, no page past RERUN_PARITY_PAGES). The action's own
            retries are outside these figures (ACTION_RETRIES_UNCOUNTED).
            ROUTE_MIN_QUOTA is this figure.
Loops read one paginated jobs listing per pause (never one job at a time), at
least POLL_SECONDS apart with pauses that double (SCHEDULES). A GET repeats
its last ETag (If-None-Match); a 304 answer reuses the copy already read and
is not counted (GitHub does not count it either). Any 403 or 429 stops the
job's reads at once (Stopped): it never waits for a rate limit to reset.
GCE_PICKUP_TIMEOUT_MIN is capped at MAX_PICKUP_MINUTES, the longest timeout
whose watchdog and pickup schedules fit their caps, so no loop ends early on
its cap.

Spot preemption. A pool shard whose runner was lost mid-shard is re-run on
GitHub-hosted runners, that shard only (backend-ci.yml job gce-rerun, checks
"<suite> shard <n> (hosted rerun)"). The proof is read from the shard job's
own status in the jobs listing the result reader already reads
(runner_lost()): GitHub failed the job while one of its steps was still
unfinished and no step failed. A shard that ran its tests and failed, or
whose step failed, stays red and is never re-run. Backend Tests Pass counts
"preempted, then its hosted rerun passed" as that shard's one passing leg,
and nothing else about a preempted leg. The rerun is made only when the
shard job finished (its own completed_at) within rerun_cutoff() of the
result reader's start: the longest planned shard job's own timeout-minutes
plus LOST_RUNNER_LAG_MINUTES, so a preemption anywhere inside a shard's
allowed run time still reruns, and the group's longest path stays bounded;
later, the shard stays red, and it is recorded as preempted_late (late: not
re-run). The ledger counts a shard still unfinished at the result reader's
end as lost too, and a group whose result reader failed as unknown.

Races (README, "Races"), each with a named test and a log line naming it:
  cancel-vs-watchdog-start  pickup cancels on its own deadline while the
            watchdog has not started; a watchdog that starts before the cancel
            lands could read every shard picked up. It reads the finished
            pickup job in the same listing and chooses hosted (RACE_CANCEL).
            Left open: the seconds between pickup's cancel request and its
            job being listed as finished. When that bites (the watchdog chose
            gce, then the cancel landed), the result reader reads planned
            shards as "none" on the pool leg and names the race there, in
            the merge group's run, but only when pickup finished no more than
            RACE_TOLERANCE_SECONDS before the latest of those shards (or
            after it); otherwise it says they were cancelled or timed out
            after the watchdog chose the pool.
  missing_job_404_count  (the scaler, gcp-runners/autoscaler/scaler.py).

Fork check (route, fork_check). The pool runs the merge group's own code
(its setup, conftest and tests), so route dispatches only a group whose every
pull request's head repository is exactly TRUSTED_REPO. The members come from
git, never from an editable pull request body: the merge queue (merge method
MERGE) adds one two-parent "Merge pull request #N from ..." commit per pull
request, the member's head as its second parent. Under HEADGREEN the event's
base_sha can be the entry ahead in the queue, itself unlanded, whose pull
requests are in this group's checkout too; so the chain is walked from the
group's head down to what has LANDED on dev (one comparison of dev with the
head: its merge base), not only to base_sha, which must lie on that chain.
Each merge commit's pull request is then read (pulls/N) and bound to it: its
number, its head equal to that commit's second parent, its base dev of this
repository. Hosted (never gce), with the reason logged, when: any head
repository is not exactly TRUSTED_REPO (a deleted fork's is null); any
commit on the chain is missing from the comparison or is not such a merge
commit; the comparison lists fewer commits than it counts; the chain names a
pull request twice or holds more than MAX_GROUP_PRS commits; the event cannot
be read or is not this run's dev merge group; or any read fails, is refused
or would pass route's call cap. One comparison plus one read per pull
request: FORK_CHECK_CALLS at most, inside route's cap.
Expected causes of hosted, all fail-closed: the comparison is not paged, so
a group whose comparison with dev holds more than 250 commits (every pull
request's own commits count, not only the merge commits) is hosted; and
MERGE_SUBJECT depends on the repository's merge-commit message setting
staying GitHub's default ("Merge pull request #N from ..."): set to the pull
request title (or title and description), no merge commit matches and every
group is hosted, without other warning (as the chain already depends on
merge method MERGE and HEADGREEN).
Trusted code (the in-band script bypass is closed): the route job checks
this script out at the landed dev tip (github.event.merge_group.base_ref,
refs/heads/dev: reviewed, merged code; sparse .github/scripts,
persist-credentials: false; test_gce_route.py pins the ref), never at the
group's own head and never at base_sha. Under HEADGREEN base_sha can be the
unlanded head of the entry ahead, whose pull requests fork_check counts as
members of this group (it walks from landed dev), so a base_sha checkout
would let a fork pull request that edits this script judge the entry behind
it. From the dev tip, no queued pull request (this entry's or one ahead) can
change this script (fork_check included) for any run that judges it. The dev
tip may be newer than base_sha; it is still landed code, and fork_check
reads the chain from the event and the API, not from the checkout. A dev
tip without this script fails the job: nothing is dispatched (hosted).
Otherwise the landed script decides, so a change to it takes effect for
groups queued after it lands.
Residual, not covered here (this fix does not close these):
  - The workflow file itself. GitHub runs a merge_group workflow from the
    group's own head commit, its GITHUB_SHA (not read back here), so a
    group member that edits backend-queue-ci.yml can drop the base_ref ref,
    skip this script, or dispatch on its own with the job's actions: write.
    Only review of /.github/ guards that: code-owner review of /.github/ on
    the dev ruleset would, once enabled; it read back OFF (fork-risk proof,
    section 8), so it stays a go/no-go item.
  - The GCE run. backend-queue-gce.yml is dispatched onto the group's own
    queue branch, so its relay (actions: read) and pickup (actions: write,
    cancel of its own run) run the group's own checkout of this script.
    C1-C3 (the scaler's admission, pool README, ruling 9) bound what such
    code can obtain from the pool.
  - No downstream re-check. Relay and capacity check only the queue ref
    and the parent binding, and the scaler's trusted() checks only the head
    repository and the dev queue branch, so a dispatch made by another job
    with actions: write is not refused for a fork. An out-of-band mirror of
    this check (in the scaler's admission or the pinned backend-shards.yml)
    is not built yet.
Timeout: the route job's timeout-minutes (12) covers the per-operation
timeouts: CALL_CAPS["route"] calls (17) at REQUEST_TIMEOUT_SECONDS (30)
each, plus LEDGER_READS (2) ledger archive fetches from storage at
DOWNLOAD_TIMEOUT_SECONDS (60) each (not counted as REST calls):
17 x 30 + 2 x 60 = 630 s (test_gce_route.py pins timeout_minutes * 60 >=
that sum); the ~90 s left is deliberate headroom for the checkout. These are
urllib per-socket-operation timeouts (connect, each read), not a wall-clock
bound: a trickling response or a slow DNS lookup can take longer, so this
is not a hard bound. A job that does time out before the dispatch (its last
call) still fails closed: no dispatch, and backend runs hosted, but as a
failed route job.

Why this shape: a job-level `uses:` of another repository is resolved for
every run that loads the file, even when the job is skipped. Only
backend-queue-gce.yml names the trusted repository, and GitHub loads it only
when "route" dispatches it, so Backend CI on pull requests, pushes and
unrouted merge groups never resolves that reference. A GCE run that fails to
start (for example an unreachable pin) only sends its group to hosted.

Any doubt (an API error, an unexpected payload, a timeout, a spent budget)
ends in hosted, except where a GCE run might exist unseen, or the watchdog's
reads of a run it found are stopped by a 403 or 429 (the result reader would
stop on the same run too): then the watchdog fails, and the group with it, in
bounded time. Nothing here can make a shard
skip or pass: "Backend Tests Pass" requires, for every planned shard, exactly
one leg that ran and succeeded.
"""

from __future__ import annotations

import http.client
import io
import json
import os
import pathlib
import re
import sys
import time
import urllib.error
import urllib.request
import zipfile
from datetime import datetime, timedelta, timezone

API = "https://api.github.com"
GCE_WORKFLOW = "backend-queue-gce.yml"
GCE_NAME = "Backend GCE shards"
QUEUE_PATH = ".github/workflows/backend-queue-ci.yml"
QUEUE_NAME = "Backend merge queue"
# Merge groups into dev only: main has no merge queue, so a
# gh-readonly-queue/main/ ref is never routed, relayed or trusted for the
# ledger (a future main queue needs its own review first).
QUEUE_BASE = "dev"
QUEUE_BASE_REF = "refs/heads/" + QUEUE_BASE
QUEUE_REF = re.compile(r"refs/heads/(gh-readonly-queue/dev/[^/\s]+)\Z")
QUEUE_BRANCH = re.compile(r"gh-readonly-queue/dev/[^/\s]+\Z")
# The fork check (fork_check): the one repository whose pull requests' code
# may run on the pool. A pull request whose head repository is anything else
# (a fork, or null: a deleted fork) sends its whole merge group hosted.
TRUSTED_REPO = "future-agi/future-agi"
# The most merge commits a group's chain from what has landed on dev can hold:
# the dev queue's max_entries_to_build (merge-queue/dev.ruleset.json;
# test_gce_route.py pins it). A longer chain is hosted, unread.
MAX_GROUP_PRS = 32
# The fork check's REST calls: one comparison of dev with the group's head,
# then one pull request read per merge commit on the chain.
FORK_CHECK_CALLS = 1 + MAX_GROUP_PRS
# The subject the merge queue writes for each member (merge method MERGE).
MERGE_SUBJECT = re.compile(r"Merge pull request #([1-9][0-9]{0,9}) from ")
COMMIT_SHA = re.compile(r"[0-9a-f]{40}\Z")
# A repository's full name, printed in the fork check's log only when it is this shape.
REPO_NAME = re.compile(r"[A-Za-z0-9_.-]{1,100}/[A-Za-z0-9_.-]{1,100}\Z")
# The full 40-character merge-commit SHA of backend-shards.yml on the
# protected main of future-agi/ci-runner-workflows: the pin that
# backend-queue-gce.yml's "backend" job calls, and equal to the runner group's
# selected-workflow pin. A placeholder until adoption: test_gce_route.py fails
# until the workflow's pin is that SHA and equals this.
TRUSTED_SHARDS_SHA = "47abf4e7c9bf3901395eb97ff633ccb04b916874"
# backend-queue-gce.yml calls the trusted shard workflow from its job named
# "backend", so its checks are "backend / <suite> shard <n>": the very names
# the hosted shards have inside the merge queue run.
SHARD_PREFIX = "backend / "
# Jobs of the parent merge-group run (backend-ci.yml, called as "backend").
PLAN_JOB = "backend / plan"
WATCHDOG_JOB = "backend / GCE shards"
# The GCE run's own job that cancels that run (backend-queue-gce.yml).
PICKUP_JOB = "pickup"
# The GCE run's job that merges every shard's collected-ids record into one
# artifact after the shards (backend-queue-gce.yml), and that artifact's
# name. The merge group's gce-records job copies it into that run for
# collection: one listing and one download instead of one download per shard. Its name must not start with
# "collected-ids-" (terminal parity reads those as shard records), and the
# job's name must not start with SHARD_PREFIX.
MERGE_JOB = "merge shard records"
MERGED_RECORDS = "gce-shard-records"
# The plan job's one hand-off artifact (backend-ci.yml), which the relay
# copies into this run for the trusted workflow.
HANDOFF_BUNDLE = "backend-shard-plan"
# The watchdog job's step that runs only when it chose the pool. Its
# conclusion in the jobs listing is how pickup, devflow_tick.py and
# devflow_train.py read the verdict (success: gce; skipped: hosted).
MARKER_STEP = "Shards run on the GCE pool"
# Pool runner names (the scaler's JIT names: fagi-<repository id>-<job id>).
POOL_RUNNER = re.compile(r"fagi-[1-9][0-9]*-[1-9][0-9]*\Z")
# Every merge group with backend changes plans SPLITS + METRICS_SPLITS +
# AGENTIC_EVAL_SPLITS legs (backend-ci.yml; test_gce_route.py pins the sum).
# A GCE_MAX_CONCURRENT below this can never take a group: route dispatches
# nothing then.
MIN_GROUP_SHARDS = 42
DEFAULT_PICKUP_MINUTES = 10
# The longest GCE_PICKUP_TIMEOUT_MIN whose watchdog and pickup schedules both
# fit their call caps (test_gce_route.py pins that 13 fits and 14 does not):
# a longer timeout would let pickup's cap end its wait before its stop.
MAX_PICKUP_MINUTES = 13
MAX_CONCURRENT = 300
DISCOVERY_SECONDS = 300
# The first listing read at or after DISCOVERY_SECONDS decides; if it failed,
# reads go on up to the first read at or after DISCOVERY_SECONDS + this (with
# SCHEDULES["watch"]: the reads at 735 s and then at 1215 s or the window's
# end). A run is never assumed absent on a read that failed.
DISCOVERY_GRACE_SECONDS = 480
# The watchdog decides within GCE_PICKUP_TIMEOUT_MIN + this, from its start.
WATCHDOG_EXTRA_MINUTES = 15
# Pickup cancels on its own only when the watchdog has not started (or was
# never readable) GCE_PICKUP_TIMEOUT_MIN + this many minutes after pickup
# started. A watchdog that is running is waited for: it decides within its own
# bound, and pickup stops waiting only WATCHDOG_SLACK_MINUTES after that
# bound could have ended (pickup_bounds).
PICKUP_EXTRA_MINUTES = 20
WATCHDOG_SLACK_MINUTES = 5
# No loop reads twice within this many seconds.
POLL_SECONDS = 30
RELAY_SECONDS = 30 * 60
WATCHDOG_APPEARS_SECONDS = 180
# The merge job (MERGE_JOB, backend-queue-gce.yml) times out after this many
# minutes (test_gce_route.py pins the workflow's figure to it). It starts as
# the last shard job finishes; on a runner at once, it has finished within
# MERGE_WAIT_SECONDS of the read that first saw every shard finished, and the
# pool leg reads then (result_reads). A merge job that first waits for a
# GitHub-hosted runner (saturated in overflow mode) is read every 10 minutes
# after that while reads are left, the last at 75 minutes at most (the merge
# wait moves later reads 5 minutes earlier): that queue wait is not bounded
# here, and a merge job that ends after the last read is not seen (red).
MERGE_JOB_MINUTES = 5
MERGE_WAIT_SECONDS = MERGE_JOB_MINUTES * 60
# The pool leg: shard jobs stop at their timeout (at most
# SHARD_TIMEOUT_CAP_MINUTES), plus LOST_RUNNER_LAG_MINUTES for GitHub to fail
# a lost runner's job, plus MERGE_JOB_MINUTES for the merge job after them:
# 80 minutes, its last read at 80 itself (test_gce_route.py pins it). After a
# fallback: 15 minutes for pickup's cancel to land, the last read at 15
# itself (result: last=True on that leg).
RESULT_SECONDS = {"gce": 80 * 60, "hosted": 15 * 60}
# The trusted shard workflow (backend-shards.yml) runs each leg with
# timeout-minutes min(the leg's own "timeout", this). backend-ci.yml plans
# legs of 45, 50 and 30 minutes (test_gce_route.py pins them under it).
SHARD_TIMEOUT_CAP_MINUTES = 60
# How long GitHub may take to fail a job whose runner was lost, after the
# runner went away (to be measured in the canary).
LOST_RUNNER_LAG_MINUTES = 15
# When each loop reads, in seconds from its start: (first read, first pause,
# longest pause). Pauses double up to the longest (poll_offsets).
SCHEDULES = {
    # The plan job takes minutes (changes, then a plan of up to 12): a read in
    # the first two minutes would only spend a call.
    "relay": (120, 120, 480),
    # Shards need a VM before the watchdog can choose the pool: no read 30 s
    # after the first. Pauses from 105 s (0, 105, 315, 735, 1215), and a last
    # read at the window itself (watch: last=True; 1500 s at the default
    # timeout, 1680 at the maximum): 6 reads at most at every allowed
    # GCE_PICKUP_TIMEOUT_MIN. At every one of them (1 to 13), a verdict that
    # becomes readable at any moment is read at most 285 s later than under
    # the earlier schedule (0, 30, 90, 210, 450, 930, 1410), and one readable
    # after that schedule's last read is still read, by the window's end
    # (test_gce_route.py pins both, and the 30 s minimum before the last read).
    "watch": (0, 105, 480),
    # Shards are created as pickup starts and need a VM before the watchdog
    # can choose the pool; a hosted verdict seen up to 2 minutes later only
    # moves pickup's cancel, not the group's verdict (the hosted shards run).
    "pickup": (240, 240, 600),
    # Pool shards need a VM and setup before any can finish: first read at
    # 10 minutes, then every 10 (600 to 4800 s). Once a read sees every shard
    # finished but not the merge job: MERGE_WAIT_SECONDS later, then every
    # 10 again (result_reads).
    "result-gce": (600, 600, 600),
    # After a fallback: the pickup cancel lands within seconds or minutes.
    # Reads at 1, 2, 4, 8 and 12 minutes, and at 15 (RESULT_SECONDS).
    "result-hosted": (60, 60, 240),
}
CANCEL_TRIES = 2
LEDGER_READS = 2
# urllib per-socket-operation timeouts (not wall clock): Api.send for every
# REST call, Api.download for a ledger archive fetch from storage. The route
# job's timeout-minutes covers CALL_CAPS["route"] * REQUEST_TIMEOUT_SECONDS +
# LEDGER_READS * DOWNLOAD_TIMEOUT_SECONDS (test_gce_route.py pins it).
REQUEST_TIMEOUT_SECONDS = 30
DOWNLOAD_TIMEOUT_SECONDS = 60
# Counted REST calls per job (Api.cap). A job that reaches its cap ends with
# its safe answer. test_gce_route.py pins that each cap covers its loop at
# every allowed GCE_PICKUP_TIMEOUT_MIN (1 to MAX_PICKUP_MINUTES).
CALL_CAPS = {
    # GET /rate_limit (GitHub does not count it; counted here anyway), the
    # queued-run count (overflow), the ledger listing and LEDGER_READS
    # ledger downloads, the fork check (FORK_CHECK_CALLS: the comparison and
    # one read per pull request in the group), the dispatch, which its reads
    # never spend (Api.reserve).
    "route": 6 + FORK_CHECK_CALLS,
    # The parent run once, then its jobs once per read (5 reads in RELAY_SECONDS).
    "relay": 6,
    # The queued and the in-progress GCE run listings: one page each.
    "capacity": 2,
    # The run listing, then the GCE run's jobs once per read (at most 6
    # reads, the last at the window, at any allowed timeout).
    "watch": 7,
    # The parent's jobs once per read (at most 8 reads to pickup's stop at
    # any allowed timeout), then up to CANCEL_TRIES cancel requests, which
    # its reads never spend (Api.reserve).
    "pickup": 10,
    # The GCE run's jobs once per read (8 reads in the pool leg's 80 minutes;
    # its merge wait moves later reads, never adds one: result_reads).
    "result": 8,
    # The ledger listing and LEDGER_READS ledger downloads.
    "ledger": 3,
}
# Calls the routing jobs make through actions/download-artifact, not through
# this script: the relay's one hand-off bundle. A structural bound, not a
# cap: the step downloads ONE artifact by name from ONE known run (run-id),
# so the action makes one listing of that run's artifacts of that name and
# one download request (test_gce_route.py pins the step's shape and the
# action's pinned commit).
ACTION_CALLS = {"relay": 2}
# Not counted in any figure here: the retries actions/download-artifact makes
# on its own: nothing here can count or stop them. UNVERIFIED (a reading of
# @actions/artifact v2, not of anything in this repository; a canary go/no-go
# item to measure): its cross-run lookup, getArtifactPublic, uses octokit
# plugin-retry with retries=5 and doNotRetry 400/401/403/404/422, so the
# listing is retried on a 429 (not on a 403); its download request is not
# retried (only the storage fetch after it, not a REST call). Worst case per
# copy 6 + 1 = 7, 14 for the relay's and gce-records' (4 of them already in
# the figures), so about 71 for the whole group if those retries fire
# (README, "API budget"). Not a claim that
# the action retries only on 5xx or network errors.
ACTION_RETRIES_UNCOUNTED = {"listing": 5, "download": 0}
# The whole routed group's budget, routed_group_call_budget(), stays at or
# under this (and so does group_call_budget(), a part of it). 50 before
# route's fork check; that check adds FORK_CHECK_CALLS (17) to route's cap.
GROUP_CALL_LIMIT = 83
# Terminal parity (futureagi/.ci/check_collected_ids.py) after a hosted
# rerun reads this run's listings as well as the GCE run's: one round
# (RERUN_SETTLE_PAUSES is empty; a fixed wait before it costs no call), one
# try per page and never a retry (a 403, a 429 or any other failure fails
# the verdict, red), RERUN_PARITY_PAGES pages at most in all (its
# RERUN_PAGE_CAP, pinned equal). It takes each listing's page count from its
# first page's total_count and refuses (red) a listing that needs more pages
# than are left, before reading them. The jobs listing is filter=all: every
# attempt's jobs, because producer_attempt finds the producing attempt from
# the copies a later attempt lists (filter=latest would list only the copy,
# whose attempt is not the receipt's: a correct rerun would read red). 30 a
# page: on attempt 1, this run's jobs plus one rerun per shard at most fit 3
# pages; the artifacts listing one page (both pinned). A later attempt lists
# every attempt's jobs, so it usually needs more pages than the cap: that
# group's terminal parity is red, without reading them (re-queue it).
RERUN_PARITY_ROUNDS = 1
RERUN_PARITY_PAGES = 4
# REST calls a routed group's own Backend CI run makes outside this script
# that the same group run hosted would not make (README, "API budget").
# MERGE_JOB's actions/upload-artifact/merge reads and writes artifacts with
# the runner's artifact token, not GITHUB_TOKEN's REST API (to confirm in the
# canary).
FOLLOW_ON_CALLS = {
    # Collection's records, pool leg: backend-ci.yml's gce-records job (the
    # only one with actions: read for it) runs actions/download-artifact with
    # name and run-id, ONE artifact from ONE known run: one listing of the GCE
    # run's artifacts of that name and one download of MERGED_RECORDS, then
    # copies it into this run (no REST call). A structural bound, as
    # ACTION_CALLS (its retries: ACTION_RETRIES_UNCOUNTED). Collection itself,
    # on either leg, reads only its own run through the runner.
    "collection": 2,
    # Terminal parity, only after a hosted rerun: a cap, counted by
    # check_collected_ids.py itself (CappedPages: one try per page, never a
    # retry, RERUN_PAGE_CAP pages at most). Its other reads read the GCE run
    # in place of this run: no more than the hosted leg makes.
    "terminal-parity-rerun": RERUN_PARITY_ROUNDS * RERUN_PARITY_PAGES,
}
DEFAULT_THRESHOLD = 40
DEFAULT_KILL_PCT = 10
# The preemption ledger: one artifact per routed group's result job, each
# holding every group record of the newest earlier ledgers plus its own.
LEDGER_NAME = "gce-preemption-ledger"
LEDGER_FILE = "ledger.json"
LEDGER_MAX_BYTES = 1 << 20
LEDGER_KEEP = timedelta(days=7)
TRAILING = timedelta(hours=24)
# The shortest time one routed group holds its pool slots: a GCE run spends
# about 11 minutes starting VMs and setting up before any test runs (README,
# capacity math), so no real group holds them for less than this. To be
# measured in the canary. max_routed_24h derives the ledger's sanity cap from
# it.
MIN_GROUP_MINUTES = 10
GROUP_KEY = re.compile(r"[1-9][0-9]{0,19}/[1-9][0-9]{0,3}\Z")
DB_ARTIFACT = re.compile(r"backend-db-[0-9]+-[0-9]+\Z")
DB_RECIPE = re.compile(r"[A-Za-z0-9._:-]{1,256}\Z")
PYTEST_WORKERS = re.compile(r"(0|[1-9]|1[0-4])\Z")
NUMBER = re.compile(r"[1-9][0-9]{0,19}\Z")
OUTCOMES = ("success", "failure", "running", "none", "preempted")
RACE_CANCEL = "cancel-vs-watchdog-start"
# The race is named when pickup's job finished no more than this long before
# the latest "none" shard job finished (or any time after it): pickup ends
# seconds after sending its cancel, and pool shards take a while to finish
# cancelling. To be checked against a recorded payload in the canary.
RACE_TOLERANCE_SECONDS = 5 * 60


class ApiError(Exception):
    """A failed or unexpected API answer. Its text never holds a body."""


class Stopped(ApiError):
    """A 403 or 429, or this job's REST call cap: the job reads nothing more."""


class RateLimited(Stopped):
    """A 403 or 429 that GitHub marked as a rate limit. `wait` is the number of
    seconds until it resets (from Retry-After or X-RateLimit-Reset); it is
    reported, never waited for."""

    def __init__(self, text, wait):
        super().__init__(text)
        self.wait = wait


class BudgetSpent(Stopped):
    """This job's REST call cap (CALL_CAPS) is spent."""


class Undecidable(Exception):
    """The watchdog cannot rule out a GCE run it cannot see (the listing not
    readable when it had to decide, or two runs for one attempt), or cannot
    read a run it found (a 403 or 429: the result reader, reading that run
    with the same token, could not pass a hosted verdict either). It fails, so
    Backend Tests Pass fails in bounded time; it never claims hosted while
    pool shards may also run."""


class _NoRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, *args, **kwargs):
        return None


def rate_limit_wait(status, headers, clock=time.time):
    """Seconds until a 403/429 rate limit resets, else None. Reads only
    Retry-After and the X-RateLimit-* headers, never the body."""
    if status not in (403, 429) or headers is None:
        return None
    retry = (headers.get("Retry-After") or "").strip()
    if re.fullmatch(r"[0-9]{1,6}", retry):
        return int(retry)
    remaining = (headers.get("X-RateLimit-Remaining") or "").strip()
    reset = (headers.get("X-RateLimit-Reset") or "").strip()
    if remaining == "0" and re.fullmatch(r"[0-9]{1,12}", reset):
        return max(0, int(reset) - int(clock()))
    return None


class Api:
    """The REST API with this job's call counter.

    `counted` is every request sent, whatever its answer (a request that got
    no answer is counted too), except a 304 to a conditional GET, which is
    `conditional` and free. A request past `cap` is never sent, and a GET
    never spends the last `reserve` calls of the cap (kept for a write)."""

    def __init__(self, token, base=API, cap=None):
        self.token, self.base, self.cap = token, base, cap
        self.reserve = 0
        self.counted, self.conditional = 0, 0
        self.etags = {}
        self.opener = urllib.request.build_opener(_NoRedirect)
        # Artifact archives are served from a storage URL: fetched without
        # the token, and not a REST call.
        self.plain = urllib.request.build_opener()

    def send(self, method, path, body=None):
        """(status, raw body, headers)."""
        what = f"{method} {path.split('?')[0]}"
        if self.cap is not None and self.counted >= self.cap - (self.reserve if method == "GET" else 0):
            raise BudgetSpent(f"{what}: this job's REST call budget of {self.cap} is spent")
        url = self.base + path
        headers = {
            "Authorization": "Bearer " + self.token,
            "Accept": "application/vnd.github+json",
            "X-GitHub-Api-Version": "2022-11-28",
            "User-Agent": "backend-gce-route",
        }
        cached = self.etags.get(url) if method == "GET" else None
        if cached:
            headers["If-None-Match"] = cached[0]
        data = None if body is None else json.dumps(body).encode()
        request = urllib.request.Request(url, data=data, method=method, headers=headers)
        try:
            with self.opener.open(request, timeout=REQUEST_TIMEOUT_SECONDS) as response:
                self.counted += 1
                raw = response.read()
                etag = response.headers.get("ETag")
                if method == "GET" and response.status == 200 and etag:
                    self.etags[url] = (etag, raw)
                return response.status, raw, response.headers
        except urllib.error.HTTPError as err:
            if err.code == 304 and cached:
                self.conditional += 1
                return 200, cached[1], err.headers
            self.counted += 1
            if err.code in (403, 429):
                wait = rate_limit_wait(err.code, err.headers)
                if wait is not None:
                    raise RateLimited(f"{what}: rate-limited (HTTP {err.code}, resets in {wait} s)", wait) from None
                raise Stopped(f"{what}: refused (HTTP {err.code})") from None
            return err.code, b"", err.headers
        except (urllib.error.URLError, http.client.HTTPException, OSError) as err:
            self.counted += 1
            raise ApiError(f"{what}: {type(err).__name__}") from None

    def call(self, method, path, body=None):
        status, raw, _ = self.send(method, path, body)
        return status, raw

    def get(self, path):
        status, raw = self.call("GET", path)
        try:
            body = json.loads(raw) if status == 200 else None
        except ValueError:
            body = None
        if not isinstance(body, dict):
            raise ApiError(f"GET {path.split('?')[0]}: HTTP {status}")
        return body

    def post(self, path, body=None):
        return self.call("POST", path, body)[0]

    def download(self, path):
        """An artifact archive's bytes: one REST call (its 302), then the
        archive from the storage URL it names, without the token."""
        status, _, headers = self.send("GET", path)
        location = (headers.get("Location") if headers is not None else None) or ""
        if status != 302 or not location.startswith("https://"):
            raise ApiError(f"GET {path.split('?')[0]}: HTTP {status}, no archive location")
        request = urllib.request.Request(location, headers={"User-Agent": "backend-gce-route"})
        try:
            with self.plain.open(request, timeout=DOWNLOAD_TIMEOUT_SECONDS) as response:
                raw = response.read(LEDGER_MAX_BYTES + 1)
        except (urllib.error.URLError, http.client.HTTPException, OSError) as err:
            raise ApiError(f"artifact archive: {type(err).__name__}") from None
        if len(raw) > LEDGER_MAX_BYTES:
            raise ApiError("artifact archive: too large")
        return raw


def spent(api, keep=0):
    """True once `api` has at most `keep` calls of its cap left."""
    cap = getattr(api, "cap", None)
    return cap is not None and api.counted >= cap - keep


def poll_offsets(window, first, pause, longest, last=False):
    """Seconds from a loop's start at which it reads: `first`, then pauses
    from `pause` doubling up to `longest`, none past `window`. With `last`, a
    final read at `window` itself when the schedule ends before it."""
    out, at = [], first
    while at <= window:
        out.append(at)
        at += pause
        pause = min(2 * pause, longest)
    if last and (not out or out[-1] < window):
        out.append(window)
    return out


def polls(offsets, now, sleep):
    """Sleep until each offset from the first call, yielding the seconds
    elapsed: one read per yield."""
    start = now()
    for offset in offsets:
        wait = offset - (now() - start).total_seconds()
        if wait > 0:
            sleep(wait)
        yield (now() - start).total_seconds()


def result_reads(offsets, settled):
    """The result reader's read offsets, read lazily: `offsets` (its leg's
    schedule) until `settled` holds the offset of a read that saw every
    planned shard finished but the run not over (on the pool leg: the merge
    job not listed finished). Then MERGE_WAIT_SECONDS after that read, and
    from there every SCHEDULES["result-gce"] longest pause. Each of those
    reads takes the place of a later read of the schedule: never more reads
    than `offsets` holds (the cap) and none past its last."""
    out = []
    while offsets and len(out) < len(offsets):
        if not settled:
            at = offsets[len(out)]
        elif out[-1] == settled[0]:
            at = settled[0] + MERGE_WAIT_SECONDS
        else:
            at = out[-1] + SCHEDULES["result-gce"][2]
        if at > offsets[-1]:
            return
        out.append(at)
        yield at


def pages(api, path, key):
    out, page = [], 1
    while True:
        batch = api.get(f"{path}&page={page}").get(key)
        if not isinstance(batch, list):
            raise ApiError(f"GET {path.split('?')[0]}: no {key}")
        out += batch
        if len(batch) < 100 or page >= 20:
            return out
        page += 1


def title(run_id, attempt):
    """The GCE run's run-name: how both sides (and the scaler) find its parent."""
    return f"{GCE_NAME} for run {run_id} attempt {attempt}"


def plan_legs(shards):
    """{"<suite>/<group>": leg} of the shard plan, which must be well formed."""
    legs = json.loads(shards)["include"]
    out = {}
    for leg in legs:
        if not (
            isinstance(leg, dict)
            and isinstance(leg.get("name"), str)
            and isinstance(leg.get("suite"), str)
            and type(leg.get("group")) is int
        ):
            raise ValueError("malformed shard plan")
        out[f"{leg['suite']}/{leg['group']}"] = leg
    if not out or len(out) != len(legs):
        raise ValueError("empty or duplicated shard plan")
    return out


def planned(shards):
    """{check name: "<suite>/<group>"} of the shard plan, which must be well formed."""
    out = {f"{SHARD_PREFIX}{leg['name']} shard {leg['group']}": key for key, leg in plan_legs(shards).items()}
    if len(out) != len(json.loads(shards)["include"]):
        raise ValueError("empty or duplicated shard plan")
    return out


def pickup_minutes(value):
    """GCE_PICKUP_TIMEOUT_MIN: 1 to MAX_PICKUP_MINUTES (13) minutes, default
    10. A longer whole number (up to 99) is cut to MAX_PICKUP_MINUTES;
    anything else is the default."""
    value = (value or "").strip()
    if re.fullmatch(r"[1-9][0-9]?", value):
        return min(int(value), MAX_PICKUP_MINUTES)
    return DEFAULT_PICKUP_MINUTES


def max_concurrent(value):
    """GCE_MAX_CONCURRENT as a number from 1 to 300, or None (unset or
    invalid: the pool takes nothing)."""
    value = (value or "").strip()
    if re.fullmatch(r"[1-9][0-9]{0,2}", value) and int(value) <= MAX_CONCURRENT:
        return int(value)
    return None


def kill_pct(value):
    """GCE_PREEMPT_KILL_PCT: a whole percentage from 0 to 100, default 10."""
    value = (value or "").strip()
    if re.fullmatch(r"0|[1-9][0-9]?|100", value):
        return int(value)
    return DEFAULT_KILL_PCT


def pickup_bounds(limit):
    """(budget, stop) in seconds from pickup's start. Before `budget` pickup
    only follows the watchdog. After it, pickup cancels if the watchdog has
    not started (or was never readable). A running watchdog is waited for
    until `stop`: its own bound (limit + WATCHDOG_EXTRA_MINUTES from its
    start, which was before `budget`) plus WATCHDOG_SLACK_MINUTES."""
    budget = (limit + PICKUP_EXTRA_MINUTES) * 60
    return budget, budget + (limit + WATCHDOG_EXTRA_MINUTES + WATCHDOG_SLACK_MINUTES) * 60


def watch_seconds(limit):
    return (limit + WATCHDOG_EXTRA_MINUTES) * 60


def group_call_budget():
    """The most REST calls the ROUTING JOBS of one routed group can make
    (README, "API budget"): every job's cap, plus the calls
    actions/download-artifact makes for the relay (ACTION_CALLS, without its
    own retries: ACTION_RETRIES_UNCOUNTED). A 304 is not counted. The hosted
    rerun job of a preempted shard makes none itself: it is a job of the
    merge group's own run, and reads that run's artifacts through the
    runner. Not included: FOLLOW_ON_CALLS (routed_group_call_budget)."""
    return sum(CALL_CAPS.values()) + sum(ACTION_CALLS.values())


def routed_group_call_budget():
    """The most REST calls the WHOLE of one routed group spends that the same
    group run hosted would not, at most GROUP_CALL_LIMIT: the routing jobs
    (group_call_budget) plus FOLLOW_ON_CALLS, collection's copy of the
    merged records and terminal parity's one read of this run's listings
    after a hosted rerun (README, "API budget"). Every call is capped by its
    maker except the two actions/download-artifact copies, whose two calls
    each are a structural bound and whose own retries are not counted
    (ACTION_RETRIES_UNCOUNTED)."""
    return group_call_budget() + sum(FOLLOW_ON_CALLS.values())


def rerun_cutoff(legs):
    """Seconds from the result reader's start within which a preempted shard
    must have finished (its completed_at) to re-run hosted: the longest planned shard job's
    own timeout-minutes (the trusted workflow runs a leg for min(its
    "timeout", SHARD_TIMEOUT_CAP_MINUTES); an unreadable timeout counts as
    that cap) plus LOST_RUNNER_LAG_MINUTES. Every shard job had a runner
    before the watchdog chose the pool, so before the result reader started:
    a shard lost anywhere inside its own run time is failed within this."""
    longest = max(
        leg.get("timeout") if type(leg.get("timeout")) is int and 0 < leg["timeout"] <= SHARD_TIMEOUT_CAP_MINUTES
        else SHARD_TIMEOUT_CAP_MINUTES
        for leg in legs.values())
    return (longest + LOST_RUNNER_LAG_MINUTES) * 60


# route dispatches only while the repository's GITHUB_TOKEN has at least one
# more routed group's worst case left (README, "API budget"). This is a check
# of what is left now, not a reservation: groups already in flight spend from
# the same quota.
ROUTE_MIN_QUOTA = routed_group_call_budget()


def parse_time(value):
    return datetime.fromisoformat(value.replace("Z", "+00:00"))


def iso(at):
    return at.astimezone(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def picked_up(job):
    """A runner took the job: it started on one and was not skipped or cancelled first."""
    return (
        job.get("status") in ("in_progress", "completed")
        and bool(job.get("runner_name"))
        and job.get("conclusion") not in ("skipped", "cancelled")
    )


def by_name(jobs, names):
    return {name: [job for job in jobs if job.get("name") == name] for name in names}


def run_jobs(api, repo, run_id):
    return pages(api, f"/repos/{repo}/actions/runs/{int(run_id)}/jobs?filter=latest&per_page=100", "jobs")


def watchdog_leg(jobs):
    """The parent attempt's watchdog verdict from its jobs listing: "gce",
    "hosted", or None while it has not finished (or is not listed yet).

    "gce" only when exactly one watchdog job concluded success with exactly
    one MARKER_STEP that succeeded; any other finished state is "hosted"."""
    found = by_name(jobs, [WATCHDOG_JOB])[WATCHDOG_JOB]
    if not found:
        return None
    if len(found) > 1:
        return "hosted"
    job = found[0]
    if job.get("status") != "completed":
        return None
    steps = job.get("steps")
    markers = [step for step in steps if isinstance(step, dict) and step.get("name") == MARKER_STEP] if isinstance(
        steps, list) else []
    if job.get("conclusion") == "success" and len(markers) == 1 and markers[0].get("conclusion") == "success":
        return "gce"
    return "hosted"


def pickup_finished(jobs):
    """True once the GCE run's one pickup job has finished having cancelled
    its run, or been cancelled with it. Before the watchdog has decided,
    pickup finishes only that way (its "gce" answer needs the watchdog's
    verdict first)."""
    found = by_name(jobs, [PICKUP_JOB])[PICKUP_JOB]
    return (
        len(found) == 1
        and found[0].get("status") == "completed"
        and found[0].get("conclusion") in ("success", "cancelled")
    )


def find_run(api, repo, sha, name):
    """The one GCE run for this parent attempt, or None. Two are never guessed between."""
    listing = api.get(
        f"/repos/{repo}/actions/workflows/{GCE_WORKFLOW}/runs?event=workflow_dispatch&head_sha={sha}&per_page=100"
    )
    # No check of the run's "name": GitHub reports the run-name there (the
    # same text as display_title), not the workflow's GCE_NAME.
    runs = [
        run
        for run in listing.get("workflow_runs") or []
        if run.get("display_title") == name and (run.get("path") or "").endswith("/" + GCE_WORKFLOW)
    ]
    if len(runs) > 1:
        raise Undecidable(f"{len(runs)} GCE runs carry {name!r}")
    return runs[0] if runs else None


def ended(run, jobs):
    """The GCE run has ended: as listed when it was found, or every one of
    its listed jobs has finished AND PICKUP_JOB is among them. A run whose
    jobs listing does not list pickup yet has not ended: a job waiting on
    `needs` (pickup and the shard call wait on the relay) may not be listed
    until it is queued, so a finished relay alone is not the run's end. A
    relay that declined the group lists pickup as skipped (to confirm in the
    canary); a run that never started any job is ended by its own status."""
    return run.get("status") == "completed" or (
        bool(jobs)
        and bool(by_name(jobs, [PICKUP_JOB])[PICKUP_JOB])
        and all(job.get("status") == "completed" for job in jobs))


def judge(run, jobs, names, limit, at, say=print):
    """("gce" | "hosted", why) once decided, else None: keep watching.

    Lateness is measured from each shard job's own created_at (its queue
    time), never from this job's clock: a queued job never starts, so
    timeout-minutes cannot express it."""
    listed = by_name(jobs, names)
    cancelling = pickup_finished(jobs)
    if all(len(found) == 1 and picked_up(found[0]) for found in listed.values()):
        if cancelling:
            # The race: pickup cancelled this run on its own deadline before
            # this job started, and the cancel has not landed yet.
            why = (f"race {RACE_CANCEL}: every shard has a runner, but the GCE run's pickup job has already"
                   " finished (it cancelled that run on its own deadline before this watchdog started)")
            say(f"::warning title=GCE watchdog::{why}; choosing hosted")
            return "hosted", why
        return "gce", "every planned shard job has a runner"
    if ended(run, jobs):  # pickup listed, or the run itself completed
        return "hosted", "the GCE run ended before every shard had a runner"
    if cancelling:
        return "hosted", "the GCE run's pickup job has finished (it cancelled that run)"
    for name, found in listed.items():
        if len(found) > 1:
            return "hosted", f"{name!r} is listed {len(found)} times"
        for job in found:
            waited = (at - parse_time(job["created_at"])).total_seconds()
            if not picked_up(job) and waited > limit * 60:
                return "hosted", f"{name!r} had no runner {int(waited)} s after it was queued"
    return None


def watch(api, env, now=lambda: datetime.now(timezone.utc), sleep=time.sleep, say=print):
    """{leg, run_id, run_attempt}: where the shards of this merge group run.
    The one decision of the group (pickup and the scaler follow it). Reads
    the run listing until it finds the run, then that run's jobs once per
    read."""
    repo, sha = env["GITHUB_REPOSITORY"], env["GITHUB_SHA"]
    want = title(env["GITHUB_RUN_ID"], env["GITHUB_RUN_ATTEMPT"])
    names = planned(env["SHARDS"])
    limit = pickup_minutes(env.get("PICKUP_TIMEOUT_MIN"))
    cap = watch_seconds(limit)
    # last_ok: did the most recent read succeed? A run is assumed absent only
    # on a listing read that succeeded and showed none.
    run, last_ok = None, False

    def decided(leg, why):
        say(f"Shards run on {leg}: {why}.")
        return {
            "leg": leg,
            "run_id": str(run["id"]) if run else "",
            "run_attempt": str(run.get("run_attempt") or 1) if run else "",
        }

    # The last read at the window itself: a verdict readable just before the
    # window ends is still read (SCHEDULES["watch"]).
    for elapsed in polls(poll_offsets(cap, *SCHEDULES["watch"], last=True), now, sleep):
        try:
            if run is None:
                run = find_run(api, repo, sha, want)  # Undecidable propagates: the job fails
            if run is not None:
                verdict = judge(run, run_jobs(api, repo, run["id"]), names, limit, now(), say)
                if verdict:
                    return decided(*verdict)
            last_ok = True
        except ValueError as e:  # an unreadable job time: the run is known, so it is read to the end
            return decided("hosted", str(e))
        except Stopped as e:
            if run is None:
                # The route job's dispatch was accepted, so a run may exist
                # that this job cannot see: never claim hosted beside it.
                raise Undecidable(f"the GCE run listing could not be read: {e}") from None
            if not isinstance(e, BudgetSpent):
                # A 403 or 429 on the run's jobs: the result reader reads the
                # same run with the same token, and it re-raises a stopped
                # read, so a hosted verdict here could never pass; it would
                # only leave pool shards running beside the hosted ones until
                # the result job failed. Fail now (red), in bounded time.
                # Pickup reads this job as finished without the marker step
                # and cancels the GCE run.
                raise Undecidable(f"the GCE run's jobs could not be read: {e}") from None
            # This job's own call cap (never reached on its schedule): the
            # result reader has its own. Pickup cancels the GCE run once it
            # reads this verdict.
            return decided("hosted", f"reads stopped: {e}")
        except (ApiError, KeyError, TypeError) as e:
            last_ok = False
            say(f"::warning title=GCE watchdog::{e}; reading again")
        if run is None and elapsed >= DISCOVERY_SECONDS:
            if last_ok:
                return decided("hosted", f"no {want!r} run within {DISCOVERY_SECONDS} s")
            if elapsed >= DISCOVERY_SECONDS + DISCOVERY_GRACE_SECONDS:
                raise Undecidable("the GCE run listing was not readable when the discovery window ended")
    if run is None:
        raise Undecidable("the GCE run listing was not readable when the discovery window ended")
    # Pickup cancels the GCE run once it reads this verdict, and the scaler
    # admits nothing for a finished watchdog.
    return decided("hosted", f"no decision within {cap // 60} minutes")


def runner_lost(job):
    """Proven spot preemption, read from the job's own status: a pool runner
    took it, GitHub failed it while one of its steps was still unfinished,
    and none of its steps failed, timed out or was cancelled. A failed step
    (tests that failed, or a step error) is never this: that is a real red."""
    steps = job.get("steps")
    if not (
        job.get("status") == "completed"
        and job.get("conclusion") == "failure"
        and POOL_RUNNER.fullmatch(job.get("runner_name") or "")
        and isinstance(steps, list)
        and steps
        and all(isinstance(step, dict) for step in steps)
    ):
        return False
    if any(step.get("conclusion") in ("failure", "timed_out", "cancelled") for step in steps):
        return False
    return any(step.get("status") != "completed" for step in steps)


def classify(found):
    """One shard's GCE outcome: success, failure, running, none (no verdict)
    or preempted (runner_lost)."""
    if not found:
        return "none"
    if len(found) > 1:
        return "failure"  # never guess between two jobs of one name
    job = found[0]
    if not job.get("runner_name") or job.get("conclusion") == "skipped":
        return "none"
    if job.get("status") != "completed":
        return "running"
    if job.get("conclusion") == "success":
        return "success"
    if job.get("conclusion") == "cancelled":
        return "none"
    if runner_lost(job):
        return "preempted"
    return "failure"


def run_over(jobs, leg):
    """The GCE run has ended as far as its jobs listing shows: every listed
    job has finished and, on the pool leg, MERGE_JOB is among them (a job
    waiting on `needs` may not be listed yet, and gce-records copies its
    artifact)."""
    return (
        bool(jobs)
        and all(job.get("status") == "completed" for job in jobs)
        and (leg != "gce" or bool(by_name(jobs, [MERGE_JOB])[MERGE_JOB]))
    )


def race_landed(jobs, listed, names, cancelled):
    """True when the "none" shards' end fits pickup's own cancel: pickup's
    one job finished having cancelled its run (or with it), no more than
    RACE_TOLERANCE_SECONDS before the latest of those shard jobs finished,
    or after it. A shard that is not listed, or any time that cannot be
    read, is never taken as the race."""
    found = by_name(jobs, [PICKUP_JOB])[PICKUP_JOB]
    if not pickup_finished(jobs):
        return False
    try:
        picked = parse_time(found[0]["completed_at"])
        ends = [parse_time(job["completed_at"])
                for name, key in names.items() if key in cancelled for job in listed[name]]
        # A time without a UTC offset is unreadable here (never compared
        # with one that has an offset: no TypeError out of result()).
        if any(at.tzinfo is None for at in [picked] + ends):
            return False
        return (len(ends) >= len(cancelled) > 0
                and picked >= max(ends) - timedelta(seconds=RACE_TOLERANCE_SECONDS))
    except (KeyError, TypeError, ValueError, AttributeError):
        return False


def result(api, env, now=lambda: datetime.now(timezone.utc), sleep=time.sleep, say=print):
    """({"<suite>/<group>": outcome} for every planned shard, [rerun legs],
    [late keys]), once every job of the GCE run has finished (run_over), or
    the budget is spent: then a shard still going is "running", which the
    gate counts as a leg that ran. Reads that run's jobs once per read.

    The rerun legs are the plan's own legs of the shards proven preempted,
    on the pool leg only, and only when every one of them finished within
    rerun_cutoff() of this job's start: judged by the shard job's own
    completed_at, or, only when that time cannot be read, by the first read
    that saw it finished (at or before the first read at or after the
    cutoff). One that finished later keeps the group red, so then none
    re-runs. The late keys are the preempted shards that finished past that
    bound, never re-run: the ledger's preempted_late. An in-time shard that
    is not re-run only because another was late is not late."""
    repo, leg = env["GITHUB_REPOSITORY"], env["LEG"]
    run_id = env["GCE_RUN_ID"]
    if not NUMBER.fullmatch(run_id) or leg not in RESULT_SECONDS:
        raise ValueError("invalid GCE run or leg")
    names = planned(env["SHARDS"])
    legs = plan_legs(env["SHARDS"])
    cutoff = rerun_cutoff(legs)
    start = now()
    jobs, seen = None, {}
    offsets = poll_offsets(RESULT_SECONDS[leg], *SCHEDULES[f"result-{leg}"], last=leg == "hosted")
    # Without a readable completed_at: the first read at or after the cutoff
    # still admits a rerun.
    admit = next((offset for offset in offsets if offset >= cutoff), cutoff)
    # The read's scheduled offset, not its clock (which runs a little past
    # it), is the fallback's time. On the pool leg, once a read has seen every
    # shard finished but not the merge job, the next read comes
    # MERGE_WAIT_SECONDS after it, in place of a later one (result_reads).
    # Every shard was seen at a read of the schedule itself by then, so
    # `seen` and `admit` are unchanged by it.
    settled, scheduled = [], []

    def reads():
        for at in result_reads(offsets, settled):
            scheduled.append(at)
            yield at

    for _ in polls(reads(), now, sleep):
        offset = scheduled[-1]
        try:
            jobs = run_jobs(api, repo, run_id)
        except Stopped:
            raise
        except ApiError as e:
            say(f"::warning title=GCE shard results::{e}; reading again")
            continue
        for name, found in by_name(jobs, names).items():
            if name not in seen and found and all(job.get("status") == "completed" for job in found):
                seen[name] = offset
        if run_over(jobs, leg):
            break
        if leg == "gce" and not settled and len(seen) == len(names):
            settled.append(offset)
    if jobs is None:
        raise ApiError("the GCE run's jobs were never readable")
    listed = by_name(jobs, names)
    outcomes = {key: classify(listed[name]) for name, key in names.items()}
    bound = start + timedelta(seconds=cutoff)

    def in_time(name):
        try:
            done = parse_time(listed[name][0]["completed_at"])
            if done.tzinfo is None:
                raise ValueError("no UTC offset")
        except (IndexError, KeyError, TypeError, ValueError, AttributeError):
            at = seen.get(name)
            return at is not None and at <= admit
        return done <= bound

    preempted = {name: in_time(name) for name, key in names.items() if outcomes[key] == "preempted"}
    # One preempted shard too late keeps the group red whatever else re-runs:
    # then none re-runs (no hosted runner spent on a red group).
    all_in_time = all(preempted.values())
    rerun, late = [], []
    for name, key in names.items():
        outcome = outcomes[key]
        if outcome == "preempted":
            if not preempted[name]:
                late.append(key)
            if leg != "gce":
                then = ""
            elif all_in_time:
                then = "; it re-runs on GitHub-hosted runners"
                rerun.append(legs[key])
            elif preempted[name]:
                then = ("; NOT re-run: another preempted shard finished too late for a rerun, so the group stays"
                        " red whatever re-runs")
            else:
                then = (f"; NOT re-run: it finished more than {cutoff // 60} minutes after this job's start (the"
                        " longest shard timeout plus"
                        f" {LOST_RUNNER_LAG_MINUTES} minutes for GitHub to fail a lost runner's job): the shard"
                        " stays red")
            say(f"::warning title=GCE shard results::{key}: the GCE runner was lost mid-shard (spot preemption:"
                " GitHub failed the job with a step unfinished and no step failed)" + then)
        elif outcome == "failure":
            say(f"{key}: failed on the GCE pool (a test or step failure): red, never re-run.")
    cancelled = sorted(key for key, outcome in outcomes.items() if outcome == "none")
    if leg == "gce" and cancelled:
        # The watchdog chose gce only when every shard had a runner, so a
        # shard without a verdict now was cancelled after that choice.
        if race_landed(jobs, listed, names, cancelled):
            say(f"::warning title=GCE shard results::race {RACE_CANCEL}: {', '.join(cancelled)} read 'none'"
                " although the watchdog chose the GCE pool: the GCE run's pickup job cancelled its run on its own"
                " deadline, and the cancel landed after the watchdog had read every shard picked up (or the run"
                " was cancelled by hand). Backend Tests Pass fails; re-queue the group.")
        else:
            say(f"::warning title=GCE shard results::{', '.join(cancelled)} read 'none': cancelled or timed out"
                " after the watchdog chose the pool. Backend Tests Pass fails; re-queue the group.")
    return outcomes, rerun, sorted(late)


def trusted_ledger(artifact):
    """A ledger artifact written by a merge-group run of this repository.

    Not bound to a producing workflow file: a merge-group run executes the
    queued commit's own workflow files, so a queued change could write a
    ledger from the expected file just as well; review of that change is
    the control (README, "Spot preemption"). A forged ledger can only stop
    routing (everything hosted) or keep it on during heavy preemption (a
    preempted shard is still re-run or red, never a pass); ledger_records
    refuses any record routing more than MAX_CONCURRENT shards, or dated
    without a UTC offset (sanity checks), check_volume refuses a trailing 24
    hours routing more than max_routed_24h, and records dated more than 5
    minutes ahead count nowhere and are dropped when written."""
    origin = artifact.get("workflow_run") or {}
    return (
        artifact.get("name") == LEDGER_NAME
        and not artifact.get("expired")
        and type(artifact.get("id")) is int
        and artifact["id"] > 0
        and isinstance(artifact.get("created_at"), str)
        and isinstance(origin.get("repository_id"), int)
        and origin.get("head_repository_id") == origin.get("repository_id")
        and bool(QUEUE_BRANCH.fullmatch(origin.get("head_branch") or ""))
    )


def ledger_records(raw):
    """{group key: record} from a ledger archive. A record: "at" (a time
    with its UTC offset; one without is unreadable), "routed" (planned
    shards, at most MAX_CONCURRENT: a sanity check), "preempted", and
    optionally "preempted_late" (of those, the ones that finished past the
    rerun bound, so were not re-run), "unfinished" (shards still running at
    the result reader's end), "history_lost" and "outcome_unknown"
    (booleans)."""
    try:
        with zipfile.ZipFile(io.BytesIO(raw)) as archive:
            if archive.getinfo(LEDGER_FILE).file_size > LEDGER_MAX_BYTES:
                raise ValueError("too large")
            data = json.loads(archive.read(LEDGER_FILE))
        groups = data["groups"]
        if data.get("schema") != 1 or not isinstance(groups, dict):
            raise ValueError("schema")
        for key, record in groups.items():
            routed, preempted = record["routed"], record["preempted"]
            unfinished = record.get("unfinished", 0)
            late = record.get("preempted_late", 0)
            if not (
                GROUP_KEY.fullmatch(key)
                and type(routed) is int
                and type(preempted) is int
                and type(unfinished) is int
                and type(late) is int
                and 0 <= late <= preempted
                and 0 <= unfinished
                and preempted + unfinished <= routed <= MAX_CONCURRENT
                and type(record.get("history_lost", False)) is bool
                and type(record.get("outcome_unknown", False)) is bool
            ):
                raise ValueError("record")
            # A time without an offset cannot be compared with now (a
            # TypeError later): unreadable here instead.
            if parse_time(record["at"]).tzinfo is None:
                raise ValueError("record time")
        return groups
    except (zipfile.BadZipFile, KeyError, ValueError, TypeError, AttributeError):
        raise ApiError("the preemption ledger is unreadable") from None


def read_ledger(api, repo):
    """Every group record of the newest LEDGER_READS ledgers. Two groups that
    wrote at once each read the same earlier ledger; reading the newest two
    keeps both. One listing call and up to LEDGER_READS downloads."""
    listing = api.get(f"/repos/{repo}/actions/artifacts?name={LEDGER_NAME}&per_page=100")
    artifacts = listing.get("artifacts")
    if not isinstance(artifacts, list):
        raise ApiError("no artifacts listed")
    newest = sorted((a for a in artifacts if isinstance(a, dict) and trusted_ledger(a)),
                    key=lambda a: a["created_at"], reverse=True)[:LEDGER_READS]
    records = {}
    for artifact in newest:
        for key, record in ledger_records(api.download(f"/repos/{repo}/actions/artifacts/{artifact['id']}/zip")).items():
            known = records.get(key)
            # The same group in two ledgers: keep the record with more preempted shards.
            if known is None or record["preempted"] > known["preempted"]:
                records[key] = record
    return records


def in_trailing(record, at):
    return at - TRAILING <= parse_time(record["at"]) <= at + timedelta(minutes=5)


def max_routed_24h(maximum):
    """The most shards the pool can route in 24 hours: every one of its
    slots (`maximum`, GCE_MAX_CONCURRENT; MAX_CONCURRENT when unset or
    invalid) busy all day with groups that each hold their slots for only
    MIN_GROUP_MINUTES, the shortest a group can (12,096 at 84, 43,200 at 300).
    The fewer minutes a group holds a slot, the more groups a day fit, so the
    shortest is what bounds the day from above."""
    return (maximum or MAX_CONCURRENT) * (24 * 60 // MIN_GROUP_MINUTES)


def check_volume(records, at, maximum):
    """Refuses (ApiError, as an unreadable ledger) records whose trailing 24
    hours route more shards than the pool could take in a day
    (max_routed_24h): a sanity check, which also refuses a crude forged
    dilution of the preemption rate (it does not stop a forger: README,
    "Ledger trust")."""
    routed = sum(record["routed"] for record in records.values() if in_trailing(record, at))
    cap = max_routed_24h(maximum)
    if routed > cap:
        raise ApiError(f"the preemption ledger is unreadable: {routed} routed shards in the trailing 24 h,"
                       f" more than the pool's {cap}")


def trailing(records, at):
    """(routed, lost, unknown) over the records of the trailing 24 h: lost is
    the shards preempted plus those still unfinished when their result
    reader ended (a lost runner GitHub had not ended yet); unknown is "" or
    why the rate cannot be known (a record that lost the history before it,
    or a group whose result reader failed)."""
    routed = lost = 0
    unknown = ""
    for record in records.values():
        if in_trailing(record, at):
            routed += record["routed"]
            lost += record["preempted"] + record.get("unfinished", 0)
            if record.get("history_lost"):
                unknown = unknown or "the preemption ledger lost history"
            if record.get("outcome_unknown"):
                unknown = unknown or "a routed group's shard outcomes are unknown (its result reader failed)"
    return routed, lost, unknown


class NotSameRepo(Exception):
    """Why this merge group cannot be shown to hold only pull requests from
    TRUSTED_REPO (fork_check). Its text never holds a body."""


def queue_group(env):
    """{"base": base_sha, "head": head_sha} of this run's merge_group event
    (the file GITHUB_EVENT_PATH names), or None unless it is a merge group
    into dev whose head is this run's own commit (GITHUB_SHA) and queue
    branch (GITHUB_REF). Reads no API."""
    try:
        event = json.loads(pathlib.Path(env["GITHUB_EVENT_PATH"]).read_text(encoding="utf-8"))
        group = event["merge_group"]
        base, head = group["base_sha"], group["head_sha"]
        base_ref, head_ref = group["base_ref"], group["head_ref"]
    except (OSError, ValueError, KeyError, TypeError):
        return None
    if not (
        isinstance(base, str)
        and isinstance(head, str)
        and COMMIT_SHA.fullmatch(base)
        and COMMIT_SHA.fullmatch(head)
        and base != head
        and base_ref == QUEUE_BASE_REF
        and head_ref == env.get("GITHUB_REF")
        and head == env.get("GITHUB_SHA")
    ):
        return None
    return {"base": base, "head": head}


def group_chain(comparison, group):
    """[(pull request number, member head, merge commit)] of this merge group,
    newest first, from one comparison of dev with the group's head (its
    commits, each with its parents and message: UNVERIFIED against a recorded
    payload, to confirm in the canary; any other shape is hosted). The chain
    is the first parents from the group's head down to the comparison's merge
    base, what has landed on dev; every commit on it must be a two-parent
    merge-queue merge commit (MERGE_SUBJECT), the member's head its second
    parent. Raises NotSameRepo when the chain cannot be read whole, holds more
    than MAX_GROUP_PRS commits, names a pull request twice, or does not pass
    through the event's base_sha (or start at it)."""
    landed = (comparison.get("merge_base_commit") or {}).get("sha")
    commits, total = comparison.get("commits"), comparison.get("total_commits")
    if not (isinstance(landed, str) and COMMIT_SHA.fullmatch(landed) and isinstance(commits, list)
            and type(total) is int):
        raise NotSameRepo("the comparison of dev with this group's head is unreadable")
    if total != len(commits):
        # Not paginated: a comparison lists up to 250 commits in one answer.
        raise NotSameRepo(f"the comparison of dev with this group's head lists {len(commits)} of its {total} commits")
    listed = {commit.get("sha"): commit for commit in commits if isinstance(commit, dict)}
    chain, sha, through_base = [], group["head"], group["base"] == landed
    while sha != landed:
        if len(chain) >= MAX_GROUP_PRS:
            raise NotSameRepo(f"more than {MAX_GROUP_PRS} merge commits between dev and this group's head")
        commit = listed.get(sha)
        if commit is None:
            raise NotSameRepo(f"commit {sha[:12]} of this group is not in the comparison: it cannot be mapped to a"
                              " pull request")
        parents = [parent.get("sha") if isinstance(parent, dict) else None for parent in commit.get("parents") or []]
        message = (commit.get("commit") or {}).get("message")
        subject = MERGE_SUBJECT.match(message) if isinstance(message, str) else None
        if not (subject and len(parents) == 2
                and all(isinstance(parent, str) and COMMIT_SHA.fullmatch(parent) for parent in parents)):
            raise NotSameRepo(f"commit {sha[:12]} is not a merge-queue merge commit: it cannot be mapped to a pull"
                              " request")
        through_base = through_base or sha == group["base"]
        chain.append((int(subject[1]), parents[1], sha))
        sha = parents[0]
    if not chain:
        raise NotSameRepo("no merge commit between dev and this group's head")
    if not through_base:
        raise NotSameRepo("the event's base commit is not on this group's merge-commit chain")
    numbers = {number for number, _, _ in chain}
    if len(numbers) != len(chain):
        raise NotSameRepo(f"the pull request count does not match: {len(chain)} merge commits name"
                          f" {len(numbers)} pull requests")
    return chain


def fork_check(api, repo, group):
    """("", [pull request numbers, newest first]) when every pull request in
    this merge group (group_chain) comes from TRUSTED_REPO, else (why, []).
    Fail-closed: anything it cannot read or bind (a failed, refused or
    over-cap read, an unexpected payload) is a why. One comparison, then one
    read per pull request, newest first, stopping at the first that fails:
    FORK_CHECK_CALLS at most."""
    try:
        chain = group_chain(api.get(f"/repos/{repo}/compare/{QUEUE_BASE}...{group['head']}"), group)
        for number, member, sha in chain:
            pull = api.get(f"/repos/{repo}/pulls/{number}")
            head, base = pull.get("head") or {}, pull.get("base") or {}
            if pull.get("number") != number or head.get("sha") != member:
                raise NotSameRepo(f"merge commit {sha[:12]} cannot be mapped to pull request #{number} (its head is"
                                  " not that commit's second parent)")
            if base.get("ref") != QUEUE_BASE or (base.get("repo") or {}).get("full_name") != repo:
                raise NotSameRepo(f"pull request #{number} does not target {QUEUE_BASE} of this repository")
            source = (head.get("repo") or {}).get("full_name")
            if source != TRUSTED_REPO:
                if source is None:
                    where = "a deleted repository (its head repository is null)"
                elif isinstance(source, str) and REPO_NAME.fullmatch(source):
                    where = f"another repository ({source})"
                else:
                    where = "another repository"
                raise NotSameRepo(f"pull request #{number} comes from {where}, not {TRUSTED_REPO}")
    except NotSameRepo as e:
        return str(e), []
    except ApiError as e:  # Stopped and BudgetSpent too
        return f"{e} (the group's pull requests could not all be read)", []
    except (KeyError, TypeError, ValueError, AttributeError) as e:
        return f"unexpected payload ({type(e).__name__})", []
    return "", [number for number, _, _ in chain]


def route(api, env, now=lambda: datetime.now(timezone.utc), say=print):
    """"gce" when this merge group's GCE run was dispatched, else "hosted".
    Dispatched only when fork_check finds every pull request of the group
    from TRUSTED_REPO."""
    mode, repo = env.get("MODE", ""), env["GITHUB_REPOSITORY"]
    # Exact and case-sensitive: the route job's condition (GitHub's ==)
    # ignores case, so this is the comparison that decides (merge-queue README).
    if mode not in ("gce", "overflow"):
        return "hosted"
    queue = QUEUE_REF.fullmatch(env.get("GITHUB_REF", ""))
    if not queue or not NUMBER.fullmatch(env.get("GITHUB_RUN_ID", "")) or not NUMBER.fullmatch(
        env.get("GITHUB_RUN_ATTEMPT", "")
    ):
        say("::warning title=Backend shard route::not a dev merge group; shards stay hosted")
        return "hosted"
    group = queue_group(env)
    if group is None:
        say("::warning title=Backend shard route::fork check: the merge_group event (GITHUB_EVENT_PATH) is"
            " missing, unreadable, not into dev or not this run's commit; shards stay hosted")
        return "hosted"
    # The dispatch's one call is never spent by a read.
    api.reserve = 1
    maximum = max_concurrent(env.get("MAX"))
    if maximum is None or maximum < MIN_GROUP_SHARDS:
        # The relay would decline every group anyway; dispatching would only
        # make this group's hosted shards wait for the watchdog.
        say(f"GCE_MAX_CONCURRENT is unset, invalid or below one group ({MIN_GROUP_SHARDS} shards): shards stay hosted.")
        return "hosted"
    try:
        core = (api.get("/rate_limit").get("resources") or {}).get("core") or {}
        remaining = core.get("remaining")
        if type(remaining) is not int:
            raise ApiError("no core quota")
        if remaining < ROUTE_MIN_QUOTA:
            say(f"GITHUB_TOKEN quota left {remaining} < {ROUTE_MIN_QUOTA}: shards stay hosted.")
            return "hosted"
        if mode == "overflow":
            threshold = (env.get("THRESHOLD") or "").strip()
            threshold = int(threshold) if re.fullmatch(r"[1-9][0-9]{0,4}", threshold) else DEFAULT_THRESHOLD
            count = api.get(f"/repos/{repo}/actions/runs?status=queued&per_page=1").get("total_count")
            if type(count) is not int:
                raise ApiError("no total_count")
            say(f"Queued workflow runs: {count}; threshold {threshold}.")
            if count < threshold:
                return "hosted"
        kill = kill_pct(env.get("KILL_PCT"))
        at = now()
        records = read_ledger(api, repo)
        check_volume(records, at, maximum)
        routed, preempted, unknown = trailing(records, at)
        say(f"Spot preemption in the trailing 24 h: {preempted} of {routed} routed shards; kill above {kill}%.")
        if unknown:
            say(f"::warning title=Backend shard route::spot preemption kill: {unknown}"
                " in the trailing 24 h, so the rate is unknown; routing nothing: shards stay hosted")
            return "hosted"
        if routed and preempted * 100 > kill * routed:
            say(f"::warning title=Backend shard route::spot preemption kill: {preempted} of {routed} routed shards"
                f" ({preempted * 100 // routed}%) were preempted (or still unfinished when read) in the trailing"
                f" 24 h, above GCE_PREEMPT_KILL_PCT ({kill}%); routing nothing: shards stay hosted")
            return "hosted"
        # Last before the dispatch: a group that goes hosted for any reason
        # above spends none of its calls.
        why, pulls = fork_check(api, repo, group)
        if why:
            say(f"::warning title=Backend shard route::fork check: {why}; shards stay hosted")
            return "hosted"
        say(f"Fork check: {len(pulls)} pull request(s) in this merge group, every one from {TRUSTED_REPO}: "
            + ", ".join(f"#{number}" for number in pulls) + ".")
        status = api.post(
            f"/repos/{repo}/actions/workflows/{GCE_WORKFLOW}/dispatches",
            {
                "ref": queue[1],
                "inputs": {
                    "parent_run_id": env["GITHUB_RUN_ID"],
                    "parent_run_attempt": env["GITHUB_RUN_ATTEMPT"],
                },
            },
        )
    except ApiError as err:
        say(f"::warning title=Backend shard route::{err}; shards stay hosted")
        return "hosted"
    if status not in (200, 204):
        say(f"::warning title=Backend shard route::dispatch answered HTTP {status}; shards stay hosted")
        return "hosted"
    return "gce"


def relay(api, env, now=lambda: datetime.now(timezone.utc), sleep=time.sleep, say=print):
    """True once the parent merge group's plan passed and its watchdog waits.
    Reads the parent run once (its binding), then its jobs once per read."""
    repo, sha = env["GITHUB_REPOSITORY"], env["GITHUB_SHA"]
    parent, attempt = env["PARENT_RUN_ID"], env["PARENT_RUN_ATTEMPT"]
    queue = QUEUE_REF.fullmatch(env.get("GITHUB_REF", ""))
    if not (queue and NUMBER.fullmatch(parent) and NUMBER.fullmatch(attempt)):
        say("::warning title=GCE relay::not dispatched onto a dev merge group")
        return False
    bound, planned_at = False, None
    for _ in polls(poll_offsets(RELAY_SECONDS, *SCHEDULES["relay"]), now, sleep):
        try:
            if not bound:
                run = api.get(f"/repos/{repo}/actions/runs/{int(parent)}")
                if not (
                    run.get("event") == "merge_group"
                    and run.get("path") == QUEUE_PATH
                    and run.get("name") == QUEUE_NAME
                    and (run.get("head_repository") or {}).get("full_name") == repo
                    and run.get("head_sha") == sha
                    and run.get("head_branch") == queue[1]
                    and run.get("run_attempt") == int(attempt)
                ):
                    say("::warning title=GCE relay::the named parent is not this merge group's current attempt")
                    return False
                if run.get("status") == "completed":
                    say("The merge group has already finished.")
                    return False
                bound = True
            jobs = pages(api, f"/repos/{repo}/actions/runs/{int(parent)}/attempts/{int(attempt)}/jobs?per_page=100", "jobs")
            plan = by_name(jobs, [PLAN_JOB])[PLAN_JOB]
            if len(plan) == 1 and plan[0].get("status") == "completed":
                if plan[0].get("conclusion") != "success":
                    say(f"The merge group's plan ended {plan[0].get('conclusion')}.")
                    return False
                planned_at = planned_at or now()
                watchdog = by_name(jobs, [WATCHDOG_JOB])[WATCHDOG_JOB]
                if len(watchdog) == 1:
                    if watchdog[0].get("status") == "completed":
                        say("The merge group's GCE watchdog has already decided.")
                        return False
                    return True
                if (now() - planned_at).total_seconds() > WATCHDOG_APPEARS_SECONDS:
                    say("The merge group has no GCE watchdog waiting for this run.")
                    return False
        except Stopped as e:
            say(f"::warning title=GCE relay::{e}; the group stays hosted")
            return False
        except ApiError as e:
            say(f"::warning title=GCE relay::{e}; reading again")
    say("The merge group's plan did not finish in time.")
    return False


def capacity(api, env, say=print):
    """{go, shards, db_artifact, db_recipe, pytest_workers}: the group goes to
    the pool only if its shard count fits GCE_MAX_CONCURRENT minus one whole
    group (MIN_GROUP_SHARDS) for every other GCE run that is queued or in
    progress, read from two run listings (their total_count): no run's jobs are
    read. Conservative: a run still in its relay, or listed in both, counts too.
    Unset or invalid GCE_MAX_CONCURRENT takes nothing."""
    no = {"go": "false", "shards": "", "db_artifact": "", "db_recipe": "", "pytest_workers": "0"}
    repo, own = env["GITHUB_REPOSITORY"], env["GITHUB_RUN_ID"]
    try:
        plan = json.loads(pathlib.Path(env["PLAN"]).read_text())
        shards, db_artifact, db_recipe = plan["shards"], plan["db_artifact"], plan["db_recipe"]
        plan_workers = plan.get("pytest_workers", "0")
        names = planned(shards)
        if not (
            isinstance(db_artifact, str)
            and isinstance(db_recipe, str)
            and isinstance(plan_workers, str)
            and (db_artifact == "" or DB_ARTIFACT.fullmatch(db_artifact))
            and (db_recipe == "" or DB_RECIPE.fullmatch(db_recipe))
            and PYTEST_WORKERS.fullmatch(plan_workers)
        ):
            raise ValueError("invalid shard plan metadata")
    except (OSError, ValueError, KeyError, TypeError) as err:
        say(f"::warning title=GCE capacity::unreadable shard plan ({type(err).__name__})")
        return no
    override_workers = (env.get("GCE_PYTEST_WORKERS") or "").strip()
    if override_workers:
        if PYTEST_WORKERS.fullmatch(override_workers):
            pytest_workers = override_workers
        else:
            say("::warning title=GCE capacity::invalid GCE_PYTEST_WORKERS; running one process")
            pytest_workers = "0"
    else:
        pytest_workers = plan_workers
    if pytest_workers == "1":
        pytest_workers = "0"
    maximum = max_concurrent(env.get("MAX"))
    if maximum is None:
        say("GCE_MAX_CONCURRENT is unset or invalid: the pool takes no group.")
        return no
    if not NUMBER.fullmatch(own):
        say("::warning title=GCE capacity::invalid run id; shards stay hosted")
        return no
    own_id = int(own)
    try:
        # Deterministic oldest-wins tie-breaking: count only active GCE runs
        # with id < own_id (deduplicated across queued and in_progress) so
        # simultaneous merge-queue dispatches do not mutually cancel one
        # another out. If a listing page is truncated or contains a malformed
        # run id, fail closed by counting the unlisted/unparseable entries.
        older_ids = set()
        extra_others = 0
        for status in ("queued", "in_progress"):
            listing = api.get(f"/repos/{repo}/actions/workflows/{GCE_WORKFLOW}/runs?status={status}&per_page=100")
            count, runs = listing.get("total_count"), listing.get("workflow_runs")
            if type(count) is not int or not isinstance(runs, list):
                raise ApiError(f"no {status} GCE run count")
            if count > len(runs):
                extra_others += count - len(runs)
            for run in runs:
                rid = run.get("id") if isinstance(run, dict) else None
                if type(rid) is not int:
                    extra_others += 1
                elif rid < own_id:
                    older_ids.add(rid)
        others = len(older_ids) + extra_others
    except (ApiError, KeyError, TypeError) as err:
        say(f"::warning title=GCE capacity::{err}; shards stay hosted")
        return no
    in_use = others * MIN_GROUP_SHARDS
    free = maximum - in_use
    say(f"Pool capacity {maximum}, other GCE runs {others} (counted as {in_use} shards), this group {len(names)}.")
    if len(names) > free:
        return no
    return {
        "go": "true",
        "shards": shards,
        "db_artifact": db_artifact,
        "db_recipe": db_recipe,
        "pytest_workers": pytest_workers,
    }


def watchdog_started(jobs):
    """True while the parent attempt's one watchdog job is running: it then
    decides within its own bound, so pickup waits for it."""
    found = by_name(jobs, [WATCHDOG_JOB])[WATCHDOG_JOB]
    return len(found) == 1 and found[0].get("status") == "in_progress"


def pickup(api, env, now=lambda: datetime.now(timezone.utc), sleep=time.sleep, say=print):
    """"gce" when the merge group's watchdog chose the pool (nothing to do),
    else "cancelled" after cancelling this (GCE) run: the watchdog chose
    hosted; or it had not started (or was never readable) by pickup's budget;
    or it was still running at pickup's stop, past its own bound (see
    pickup_bounds); or pickup's reads stopped (403/429, or its call cap).
    Pickup never judges the shards itself, and never cancels on its own
    clock while a running watchdog can still decide: at every allowed
    timeout its schedule, up to its stop, fits its cap (MAX_PICKUP_MINUTES),
    and its reads never spend the CANCEL_TRIES calls kept for the cancel
    (Api.reserve). A failed read keeps the last state read; with none, the
    watchdog counts as not started."""
    repo, own = env["GITHUB_REPOSITORY"], env["GITHUB_RUN_ID"]
    parent, attempt = env.get("PARENT_RUN_ID", ""), env.get("PARENT_RUN_ATTEMPT", "")
    if not (NUMBER.fullmatch(own) and NUMBER.fullmatch(parent) and NUMBER.fullmatch(attempt)):
        raise ValueError("invalid run or parent")
    budget, stop = pickup_bounds(pickup_minutes(env.get("PICKUP_TIMEOUT_MIN")))
    api.reserve = CANCEL_TRIES
    started = False

    def cancelled(why):
        say(why)
        cancel(api, repo, own, sleep)
        return "cancelled"

    for elapsed in polls(poll_offsets(stop, *SCHEDULES["pickup"], last=True), now, sleep):
        if spent(api, CANCEL_TRIES):
            # Not reached within the schedule (pinned); only a listing that
            # took more pages than one per read gets here.
            return cancelled("::warning title=GCE pickup::this job's REST call budget is spent while the"
                             " watchdog has not decided: cancelling this run")
        leg = None
        try:
            jobs = pages(api, f"/repos/{repo}/actions/runs/{int(parent)}/attempts/{int(attempt)}/jobs?per_page=100", "jobs")
            leg, started = watchdog_leg(jobs), watchdog_started(jobs)
        except Stopped as e:
            return cancelled(f"::warning title=GCE pickup::{e}: cancelling this run")
        except ApiError as e:
            say(f"::warning title=GCE pickup::{e}; reading again")
        if leg == "gce":
            say("The merge group's watchdog chose the GCE pool.")
            return "gce"
        if leg == "hosted":
            # A refused cancel fails this job (cancel raises): never retried
            # once per poll.
            return cancelled("The merge group's watchdog chose hosted: cancelling this run.")
        if elapsed > budget and not started:
            return cancelled(
                f"::warning title=GCE pickup::race {RACE_CANCEL} window opens: the merge group's watchdog had not"
                " started (or was not readable) in time, so this run is cancelled now; a watchdog that starts"
                " before the cancel lands reads this finished pickup job and chooses hosted")
    return cancelled("The merge group's watchdog did not decide within its own bound: cancelling this run.")


def cancel(api, repo, run_id, sleep=time.sleep):
    """Cancel this GCE run (never a merge-group run: this is workflow_dispatch)."""
    for _ in range(CANCEL_TRIES):
        try:
            if api.post(f"/repos/{repo}/actions/runs/{int(run_id)}/cancel") in (202, 409):
                return
        except Stopped:
            raise
        except ApiError:
            pass
        sleep(10)
    raise ApiError("cancel was not accepted")


def daily(records):
    """[(UTC day, routed, preempted, preempted late, unfinished, unknown)] of
    the ledger, oldest day first. A record whose outcomes are unknown
    (outcome_unknown) or that lost the history before it (history_lost)
    counts nowhere but in unknown, its routed shards: such a day's lost rate
    is unknown."""
    days = {}
    for record in records.values():
        day = parse_time(record["at"]).date().isoformat()
        routed, preempted, late, unfinished, unknown = days.get(day, (0, 0, 0, 0, 0))
        if record.get("outcome_unknown") or record.get("history_lost"):
            unknown += record["routed"]
        else:
            routed += record["routed"]
            preempted += record["preempted"]
            late += record.get("preempted_late", 0)
            unfinished += record.get("unfinished", 0)
        days[day] = (routed, preempted, late, unfinished, unknown)
    return [(day, *days[day]) for day in sorted(days)]


def lost_rate(routed, preempted, unfinished, unknown):
    """A day's lost rate: "unknown" when any of its records is."""
    if unknown:
        return "unknown"
    return f"{(preempted + unfinished) * 100 / routed:.1f}%"


def ledger(api, env, now=lambda: datetime.now(timezone.utc), say=print):
    """Write the preemption ledger (LEDGER): the newest ledgers' records plus
    this group's (routed: its planned shards; preempted: those proven
    preempted; preempted_late: of those, the ones that finished past the
    rerun bound and so were not re-run, PREEMPTED_LATE from the result
    reader; unfinished: those
    still "running" when the result reader's budget ended, a lost runner
    GitHub had not ended yet, which count toward the kill rate too). When
    the result reader failed (RESULT_OUTCOME is not success) no outcome is
    known: the record says so (outcome_unknown). When the earlier ledgers
    cannot be read, or their trailing 24 hours route more than
    max_routed_24h of GCE_MAX_CONCURRENT (MAX; check_volume), the record says
    so (history_lost); records over that cap are kept.
    Either way route reads the trailing 24 h rate as unknown and routes
    nothing until that record ages out. Records dated more than 5 minutes
    ahead of now are dropped. Returns the records."""
    repo, run_id, attempt = env["GITHUB_REPOSITORY"], env["GITHUB_RUN_ID"], env["GITHUB_RUN_ATTEMPT"]
    key = f"{run_id}/{attempt}"
    if not GROUP_KEY.fullmatch(key):
        raise ValueError("invalid group")
    known = env.get("RESULT_OUTCOME", "success") == "success"
    if known:
        outcomes = json.loads(env["SHARDS_RESULT"])
        if not (isinstance(outcomes, dict) and outcomes and all(value in OUTCOMES for value in outcomes.values())):
            raise ValueError("invalid shard outcomes")
        late = json.loads(env.get("PREEMPTED_LATE") or "[]")
        if not (isinstance(late, list) and len(set(late)) == len(late)
                and all(isinstance(k, str) and outcomes.get(k) == "preempted" for k in late)):
            raise ValueError("invalid late preempted shards")
        values = list(outcomes.values())
        record = {"routed": len(values), "preempted": values.count("preempted")}
        if late:
            record["preempted_late"] = len(late)
        if values.count("running"):
            record["unfinished"] = values.count("running")
    else:
        record = {"routed": len(planned(env["SHARDS"])), "preempted": 0, "outcome_unknown": True}
        say("::warning title=GCE preemption ledger::the result reader failed, so this group's shard outcomes are"
            " unknown; its record says so and routing stops until it is 24 hours old")
    at = now()
    record = {"at": iso(at), **record}
    records, lost = {}, False
    try:
        records = read_ledger(api, repo)
        check_volume(records, at, max_concurrent(env.get("MAX")))
    except ApiError as e:
        # An unreadable ledger leaves nothing to keep. Records over the volume
        # cap are kept (they age out as any record does); either way this
        # group's record marks the history lost, which stops routing for 24 h.
        lost = True
        say(f"::warning title=GCE preemption ledger::{e}; this group's record marks the history lost")
    if lost:
        record["history_lost"] = True
    records[key] = record
    records = {k: v for k, v in records.items()
               if at - LEDGER_KEEP <= parse_time(v["at"]) <= at + timedelta(minutes=5)}
    path = pathlib.Path(env["LEDGER"])
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps({"schema": 1, "groups": records}, sort_keys=True, separators=(",", ":")))
    routed, lost_shards, unknown = trailing(records, at)
    lines = ["### Spot preemption", "",
             "| Day (UTC) | Routed shards | Preempted | Preempted late | Unfinished | Unknown | Lost rate |",
             "|---|---|---|---|---|---|---|"]
    lines += [f"| {day} | {r} | {p} | {pl} | {u} | {k} | {lost_rate(r, p, u, k)} |"
              for day, r, p, pl, u, k in daily(records) if r or k]
    this = ("outcomes unknown (the result reader failed)" if not known else
            f"{record['preempted']} preempted ({record.get('preempted_late', 0)} late) and"
            f" {record.get('unfinished', 0)} unfinished")
    lines += ["", f"This group: {this}, of {record['routed']} shards."
              f" Trailing 24 h: {lost_shards} of {routed} lost"
              + (f" ({unknown}: routing stops)" if unknown else "") + "."]
    summary(env, lines)
    say("\n".join(lines))
    return records


def summary(env, lines):
    path = env.get("GITHUB_STEP_SUMMARY")
    if path:
        with open(path, "a", encoding="utf-8") as out:
            out.write("\n".join(lines) + "\n")


def group_total(env, api):
    """(counted, at most, line): one routed group's REST calls as GCE shard
    results can know them. Counted: route's (ROUTE_CALLS, passed in by the
    merge queue), the watchdog's (WATCH_CALLS) and this job's. The rest at
    their caps or bounds, since reading them would cost calls too: the GCE
    run's relay, capacity and pickup (their own summaries there hold the
    counts) and the relay's artifact download; on the pool leg also the
    ledger after this job and FOLLOW_ON_CALLS."""
    counted, bounded = {"results": api.counted}, {}
    for key, job, name in (("ROUTE_CALLS", "route", "route"), ("WATCH_CALLS", "watch", "watchdog")):
        value = env.get(key, "")
        if re.fullmatch(r"[0-9]{1,4}", value):
            counted[name] = int(value)
        else:
            bounded[name] = CALL_CAPS[job]
    bounded["relay, capacity and pickup (GCE run)"] = (
        CALL_CAPS["relay"] + CALL_CAPS["capacity"] + CALL_CAPS["pickup"] + ACTION_CALLS["relay"])
    if env.get("LEG") == "gce":
        bounded["ledger"] = CALL_CAPS["ledger"]
        bounded["collection"] = FOLLOW_ON_CALLS["collection"]
        bounded["terminal parity after a rerun"] = FOLLOW_ON_CALLS["terminal-parity-rerun"]
    here, rest = sum(counted.values()), sum(bounded.values())
    line = (f"This group's REST calls: {here} counted ("
            + ", ".join(f"{name} {n}" for name, n in counted.items())
            + f") + at most {rest} not counted here ("
            + ", ".join(f"{name} {n}" for name, n in bounded.items())
            + f") = at most {here + rest}, of a {routed_group_call_budget()}-call worst case per routed group.")
    return here, here + rest, line


def report_calls(env, command, api):
    """The job's REST call counter, in its summary and its log; for GCE shard
    results also the group's total (group_total)."""
    group = (f"{env.get('PARENT_RUN_ID')}/{env.get('PARENT_RUN_ATTEMPT')}" if env.get("PARENT_RUN_ID")
             else f"{env.get('GITHUB_RUN_ID', '')}/{env.get('GITHUB_RUN_ATTEMPT', '')}")
    line = (f"| {command} | {group} | {api.counted} | {CALL_CAPS[command]} | {api.conditional} |"
            f" {group_call_budget()} |")
    lines = ["### GCE routing REST calls", "",
             "| Job | Group (run/attempt) | Counted | Job cap | 304s (free) | Routing jobs' budget |",
             "|---|---|---|---|---|---|", line]
    if command == "result":
        lines += ["", group_total(env, api)[2]]
    summary(env, lines)
    print(f"REST calls ({command}, group {group}): {api.counted} counted of a {CALL_CAPS[command]} cap;"
          f" {api.conditional} conditional 304s, not counted.")
    if command == "result":
        print(lines[-1])


def write_outputs(values, path):
    with open(path, "a", encoding="utf-8") as out:
        for key, value in values.items():
            if "\n" in value:
                raise ValueError(f"multi-line output {key}")
            out.write(f"{key}={value}\n")


def main(argv, env=os.environ):
    command = argv[1] if len(argv) == 2 else ""
    if command not in CALL_CAPS:
        print("usage: gce_route.py route|relay|capacity|pickup|watch|result|ledger", file=sys.stderr)
        return 2
    api = Api(env.get("GH_TOKEN", ""), cap=CALL_CAPS[command])
    values = {}
    try:
        if command == "route":
            values = {"runner": route(api, env), "calls": ""}
        elif command == "relay":
            values = {"go": "true" if relay(api, env) else "false"}
        elif command == "capacity":
            values = capacity(api, env)
        elif command == "pickup":
            pickup(api, env)
        elif command == "watch":
            values = {**watch(api, env), "calls": ""}
        elif command == "result":
            outcomes, rerun, late = result(api, env)
            values = {
                "shards": json.dumps(outcomes, sort_keys=True, separators=(",", ":")),
                "rerun": json.dumps({"include": rerun}, separators=(",", ":")) if rerun else "",
                "late": json.dumps(late, separators=(",", ":")),
            }
        elif command == "ledger":
            ledger(api, env)
    finally:
        report_calls(env, command, api)
    # Route's and the watchdog's counts reach GCE shard results' group total.
    if "calls" in values:
        values["calls"] = str(api.counted)
    if values:
        write_outputs(values, env["GITHUB_OUTPUT"])
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv))
