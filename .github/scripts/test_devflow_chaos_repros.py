"""Minimal repros of the chaos campaign's findings, built from the train's
own test fixtures (test_devflow_train.py), outside the simulator. Each test
asserts the CURRENT (buggy) behaviour, so it fails once the bug is fixed:
then flip it into a regression test.

    python3 .github/scripts/test_devflow_chaos_repros.py
"""

from __future__ import annotations

import os
import sys
import unittest
from unittest import mock

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))

import test_devflow_train as fx  # noqa: E402

train = fx.train


def plan_one(rollup, members=(), now=None, failures=None):
    data = fx.data(admitted=list(members), rollups=[rollup], now=now)
    return train.plan(data, fx.REQUIRED, fx.cfg(approver="", auto_approve=False), failures or {})


def approved_rollup(number, members, checks):
    node = fx.rollup_node(number, members, checks=checks)
    return node


class StartupFailureWaitsForever(unittest.TestCase):
    """B1: a required workflow that ends startup_failure creates no check
    run, so its required check stays `missing`. red_signal returns None
    while any check is missing (devflow_train.py red_signal: `states &
    {"pending", "missing"}`), and rollup_action waits "the rollup's
    required checks are running". Nothing times it out: the rollup holds a
    building slot forever, and a real red next to it is never acted on."""

    def test_a_red_next_to_a_missing_check_is_never_acted_on(self):
        checks = [fx.run("Backend Tests Pass", "FAILURE"), fx.run("E2E Tests Pass")]  # lint: startup_failure
        rollup = approved_rollup(9001, [(1, fx.sha(1))], checks)
        member = fx.pr_node(1)
        for hours in (1, 6, 48):
            result = plan_one(rollup, [member], now=train.iso_seconds("2026-11-26T10:00:00Z") + hours * 3600)
            act = result["rollup_actions"][0]
            self.assertEqual(act["action"], "wait", hours)
            self.assertEqual(result["rollups_building"], 1)

    def test_all_checks_missing_waits_forever(self):
        rollup = approved_rollup(9002, [(1, fx.sha(1))], [])
        result = plan_one(rollup, [fx.pr_node(1)], now=train.iso_seconds("2026-11-29T10:00:00Z"))
        self.assertEqual(result["rollup_actions"][0]["action"], "wait")


class CancelledRedIsNeverRerun(unittest.TestCase):
    """B2: GitHub.failed_runs keeps only conclusion == "failure", so a
    required check red from a cancelled or timed_out run (a lost runner, a
    timeout) is re-run by nothing: Live.retry posts no rerun, writes
    retried_at, and red_signal then ignores the red for RETRY_WAIT_SECONDS
    (3 h) before the rollup splits."""

    def test_failed_runs_drops_cancelled_and_timed_out(self):
        class Reader(train.GitHub):
            def request(self, method, path, body=None, raw=False):
                self.calls += 1
                return 200, {"workflow_runs": [
                    {"id": 1, "conclusion": "cancelled", "head_sha": "a", "created_at": "2026-12-08T10:00:00Z"},
                    {"id": 2, "conclusion": "timed_out", "head_sha": "a", "created_at": "2026-12-08T10:00:00Z"},
                ]}

        runs = Reader("t", "o/r").failed_runs({"head_sha": "a", "number": 5}, "checks")
        self.assertEqual(runs, [])

    def test_the_retry_then_waits_three_hours(self):
        checks = [fx.run("Backend Tests Pass", "CANCELLED", started="2026-12-08T10:00:00Z")] + fx.green()[1:]
        for c in checks:
            c["completedAt"] = "2026-12-08T10:30:00Z"
        rollup = fx.rollup_node(9003, [(1, fx.sha(1)), (2, fx.sha(2))], checks=checks, retries=1,
                                retried_at="2026-12-08T10:31:00Z")
        now = train.iso_seconds("2026-12-08T12:00:00Z")
        act = plan_one(rollup, [fx.pr_node(1), fx.pr_node(2)], now=now)["rollup_actions"][0]
        self.assertEqual(act["action"], "wait")  # 1.5 h later: still waiting, nothing re-ran
        act = plan_one(rollup, [fx.pr_node(1), fx.pr_node(2)], now=now + 2 * 3600)["rollup_actions"][0]
        self.assertEqual(act["action"], "split")  # after 3 h: split, though the red was infra


class InfraRedEvictsAGreenMember(unittest.TestCase):
    """B7 (critical): a single-member rollup gets one retry of its own
    checks and one requeue in the queue, whatever the failure class. A
    second infra red, or a cancelled run that the retry never re-ran (B2)
    and that counts again after RETRY_WAIT_SECONDS, evicts the member with
    train:red although its code is green (on_red: `failure` only names the
    retry; the class never stops an eviction)."""

    def test_a_cancelled_run_evicts_a_single_member_after_the_wait(self):
        checks = [fx.run("Backend Tests Pass", "CANCELLED")] + fx.green()[1:]
        for c in checks:
            c["completedAt"] = "2026-12-08T10:30:00Z"
        rollup = fx.rollup_node(9006, [(1, fx.sha(1))], checks=checks, retries=1,
                                retried_at="2026-12-08T10:31:00Z")
        now = train.iso_seconds("2026-12-08T13:40:00Z")
        act = plan_one(rollup, [fx.pr_node(1)], now=now, failures={9006: "infra"})["rollup_actions"][0]
        self.assertEqual(act["action"], "evict")

    def test_two_infra_queue_reds_evict_a_single_member(self):
        rollup = fx.rollup_node(9007, [(1, fx.sha(1))], removals=2, removals_seen=1, requeues=1,
                                reason="failed_checks", actor={"__typename": "Bot", "login": "github-merge-queue"})
        act = plan_one(rollup, [fx.pr_node(1)], failures={9007: "infra"})["rollup_actions"][0]
        self.assertEqual(act["action"], "evict")


class SplitAfterAHalfOpenedDuplicates(unittest.TestCase):
    """B8: execute opens a split's halves, then closes the parent. A write
    error on the second half (a 5xx, a timeout) leaves the first half open
    and the parent open and red. The next tick splits the parent again and
    opens the first half a second time: its members sit in two open
    rollups, each running the full suite."""

    def test_the_next_tick_splits_again_over_an_open_half(self):
        red = [fx.run("Backend Tests Pass", "FAILURE")] + fx.green()[1:]
        parent = fx.rollup_node(9008, [(n, fx.sha(n)) for n in (1, 2, 3, 4)], checks=red, retries=1,
                                retried_at="2026-11-26T09:00:00Z")
        half = fx.rollup_node(9009, [(1, fx.sha(1)), (2, fx.sha(2))])
        members = [fx.pr_node(n) for n in (1, 2, 3, 4)]
        data = fx.data(admitted=members, rollups=[parent, half])
        result = train.plan(data, fx.REQUIRED, fx.cfg(), {9008: "test"})
        acts = {a["rollup"]: a for a in result["rollup_actions"]}
        self.assertEqual(acts[9008]["action"], "split")
        self.assertIn([1, 2], acts[9008]["halves"])  # #1 and #2 are already in open #9009


class UnlabelledRollupIsOrphaned(unittest.TestCase):
    """B10: open_rollup creates the pull request, then labels it. If the
    label write fails (5xx, timeout), the exception leaves an open rollup
    with no devflow:rollup label. rollups_query lists rollups by that label,
    so no tick sees it again: it is never closed, its CI runs, and its
    members re-batch into a second rollup (I4)."""

    def test_a_failed_label_write_leaves_the_rollup_open(self):
        class App(fx.FakeGitHub):
            def request(self, method, path, body=None, raw=False):
                self.calls.append((method, path, body))
                if path.endswith("/merges"):
                    return 201, {"sha": fx.sha(77), "commit": {"verification": {"verified": True}},
                                 "committer": {"login": "web-flow"},
                                 "author": {"login": fx.APP + "[bot]", "type": "Bot"}}
                if path.endswith("/pulls") and method == "POST":
                    return 201, {"number": 900, "node_id": "PR_900", "head": {"sha": fx.sha(77)}}
                if path.endswith("/labels") and method == "POST":
                    return 502, "bad gateway"
                if path.endswith("/branches/dev"):
                    return 200, {"commit": {"sha": fx.DEV}}
                return (204, None) if method == "DELETE" else (201, {})

        app = App({})
        live = train.Live("o/r", app, fx.FakeGitHub({}), fx.cfg(train_login=fx.APP))
        members = [train.member_view(fx.pr_node(n), fx.REQUIRED, fx.APP) for n in (1, 2, 3)]
        with self.assertRaises(RuntimeError):
            live.open_rollup(members)
        writes = [(m, p) for m, p, _ in app.calls]
        self.assertIn(("POST", "repos/o/r/pulls"), writes)
        self.assertNotIn(("PATCH", "repos/o/r/pulls/900"), writes)  # never closed
        # The next tick's rollup query (by label) cannot find #900.
        self.assertIn('labels: ["devflow:rollup"]', train.rollups_query())


class DequeueOfALeftEntryFailsTheTick(unittest.TestCase):
    """B3: Live.close dequeues when the tick read the rollup in the queue.
    If GitHub removed or landed it since, dequeuePullRequest errors and the
    whole close (comment, close, branch delete, run cancel) is skipped; the
    tick fails at the end of execute and counts toward MAX_FAILED_TICKS."""

    def test_close_raises_and_does_nothing_else(self):
        class App(fx.FakeGitHub):
            def graphql(self, query, **variables):
                raise RuntimeError("GraphQL errors: [{'message': 'Pull request is not in the merge queue'}]")

        app = App({})
        live = train.Live("o/r", app, fx.FakeGitHub({}), fx.cfg())
        with self.assertRaises(RuntimeError):
            live.close({"number": 7, "id": "PR_7", "in_queue": True, "branch": "b", "head_sha": None}, "why")
        self.assertEqual(app.calls, [])  # no comment, no close, no branch delete


class RemovalsPastTwentyEventsAreInvisible(unittest.TestCase):
    """B5: rollup_view counts removals in timelineItems(last: 20) (PR_FIELDS)
    and compares the count with the manifest's removals_seen. A rollup with
    20 queue events (wipes add AddedToMergeQueue events with no removal)
    keeps the same count when a new removal pushes an old one out, so a
    queue red is never seen: the rollup, still green and approved, is
    enqueued again and again with no requeue counter and never splits."""

    def test_a_new_red_removal_at_the_window_edge_reads_as_nothing(self):
        added = {"__typename": "AddedToMergeQueueEvent"}
        removed = {"__typename": "RemovedFromMergeQueueEvent", "reason": "failed_checks",
                   "actor": {"__typename": "Bot", "login": "github-merge-queue"}}
        # Before: 10 cycles (added, removed) = 20 events; the train saw 10 removals.
        before = [e for _ in range(10) for e in (added, removed)]
        node = fx.rollup_node(9005, [(1, fx.sha(1))], removals_seen=10, requeues=1)
        node["timelineItems"] = {"nodes": before[-20:]}
        self.assertEqual(train.rollup_view(node, fx.cfg(), fx.REQUIRED)["removals"], 10)
        # After one more enqueue and red removal: GitHub returns the last 20 only.
        after = before + [added, removed]
        node["timelineItems"] = {"nodes": after[-20:]}
        view = train.rollup_view(node, fx.cfg(), fx.REQUIRED)
        self.assertEqual(view["removals"], 10)  # the new removal is invisible
        act = plan_one(node, [fx.pr_node(1)])["rollup_actions"][0]
        self.assertEqual(act["action"], "enqueue")  # instead of evict/split


class SoloMarkerOutOfTheLastFiftyComments(unittest.TestCase):
    """B6: member_view reads markers from comments(last: 50). A pull request
    with 50 newer comments (bots, review threads) loses its solo marker, so
    the train sends the same head alone again (a new comment, auto-merge
    again) after GitHub dropped it from the queue."""

    def test_the_head_goes_alone_again(self):
        files = (".github/workflows/x.yml",)  # a floor path: goes alone
        node = fx.pr_node(11, files=files)
        marker = fx.comment_by_train(
            f"sent alone\n\n<!-- devflow-train:solo pr=11 sha={fx.sha(11)} -->", database_id=1)
        node["comments"] = {"nodes": [marker]}
        self.assertEqual(train.member_view(node, fx.REQUIRED, fx.APP)["solo_sha"], fx.sha(11))
        others = [{"databaseId": 100 + i, "body": "ci bot", "author": {"__typename": "Bot", "login": "x"}} for i in range(50)]
        node["comments"] = {"nodes": ([marker] + others)[-50:]}
        m = train.member_view(node, fx.REQUIRED, fx.APP)
        self.assertIsNone(m["solo_sha"])
        self.assertIsInstance(train.exclusion(m, fx.cfg(), {}, fx.DEV), train.Alone)


class OneTimeoutPerTickEndsTheLoop(unittest.TestCase):
    """B0 (live, 8 Dec 2026 run 48072608338): GitHub.request has no retry, so
    one timeout fails the tick; run_cmd raises after MAX_FAILED_TICKS failed
    ticks in a row, and the workflow dispatches the next run only after a
    clean end. #7559's isolation (execute) covers rollup writes only."""

    def test_three_ticks_with_one_timeout_each_end_the_loop(self):
        calls = []

        def tick(*a, **k):
            calls.append(1)
            raise TimeoutError("timed out")

        class Reader:
            def __init__(self, *a):
                self.limits = {}

            def file_text(self, path):
                return None

            def required_checks(self):
                return fx.REQUIRED

        with (
            mock.patch.dict("os.environ", {"REPO": "o/r", "GH_TOKEN": "t"}, clear=True),
            mock.patch.object(train, "GitHub", Reader),
            mock.patch.object(train, "tick", tick),
            mock.patch.object(train.time, "sleep", lambda s: None),
            mock.patch("sys.stdout"),
        ):
            with self.assertRaises(TimeoutError):
                train.run_cmd(train.parse_args(["tick", "--loop-minutes", "330"]))
        self.assertEqual(len(calls), train.MAX_FAILED_TICKS)


if __name__ == "__main__":
    unittest.main()
