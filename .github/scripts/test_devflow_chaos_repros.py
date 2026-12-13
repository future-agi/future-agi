"""Regression tests for the batch train chaos findings (devflow_chaos.py,
TH-13800), one class per finding, built from the train's own fixtures in
test_devflow_train.py. Each test failed on the train before its fix.

    python3 -I .github/scripts/test_devflow_chaos_repros.py
"""

from __future__ import annotations

import os
import sys
import unittest
import urllib.request
from unittest import mock

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))

import test_devflow_train as fx  # noqa: E402

train = fx.train


def setUpModule():
    fx.setUpModule()
    # No test here may reach GitHub, fixed or not.
    patcher = mock.patch.object(urllib.request, "build_opener", side_effect=AssertionError("network"))
    patcher.start()
    unittest.addModuleCleanup(patcher.stop)


def tearDownModule():
    fx.tearDownModule()


def plan_one(rollups, members=(), now=None, failures=None, **data_over):
    data = fx.data(admitted=list(members), rollups=list(rollups), now=now)
    data.update(data_over)
    return train.plan(data, fx.REQUIRED, fx.cfg(), failures or {})


def action(result, number):
    return next(a for a in result["rollup_actions"] if a["rollup"] == number)


class Clock:
    """time.monotonic and time.sleep for run_cmd: sleeping moves the clock."""

    def __init__(self):
        self.now = 0.0

    def monotonic(self):
        return self.now

    def sleep(self, seconds):
        self.now += seconds


class B0TransientErrorsNeverEndTheLoop(unittest.TestCase):
    """8 Dec 2026, run 48072608338: three ticks in a row each hit one read
    timeout (13:50, 13:59, 14:03Z) in attach_chains, and the loop ended;
    only a later push to dev started it again. #7559's isolation covers
    rollup writes in execute, not reads."""

    def reader(self, answers):
        class Reader(train.GitHub):
            def send(self, method, path, body=None, raw=False):
                self.calls += 1
                answer = answers.pop(0)
                if isinstance(answer, BaseException):
                    raise answer
                return answer

        return Reader("t", "o/r")

    def test_a_read_that_times_out_is_sent_again(self):
        reader = self.reader([TimeoutError("timed out"), (502, "bad gateway"), (200, {"ok": 1})])
        with mock.patch.object(train.time, "sleep"):
            self.assertEqual(reader.call("GET", "repos/o/r/commits/abc"), {"ok": 1})
        self.assertEqual(reader.calls, 3)

    def test_a_write_that_is_not_idempotent_is_sent_once(self):
        reader = self.reader([TimeoutError("timed out"), (201, {})])
        with mock.patch.object(train.time, "sleep"), self.assertRaises(TimeoutError):
            reader.call("POST", "repos/o/r/issues/1/comments", {"body": "x"})
        self.assertEqual(reader.calls, 1)

    def test_only_calls_safe_to_repeat_are_retried(self):
        self.assertTrue(train.idempotent("GET", "repos/o/r/pulls/1", None))
        self.assertTrue(train.idempotent("POST", "graphql", {"query": "query { x }"}))
        self.assertFalse(train.idempotent("POST", "graphql", {"query": "mutation($id: ID!) { x }"}))
        self.assertTrue(train.idempotent("POST", "repos/o/r/issues/1/labels", {"labels": ["a"]}))
        self.assertTrue(train.idempotent("DELETE", "repos/o/r/issues/1/labels/a", None))
        self.assertTrue(train.idempotent("PATCH", "repos/o/r/pulls/1", {"body": "x"}))
        for path in ("repos/o/r/issues/1/comments", "repos/o/r/merges", "repos/o/r/pulls", "repos/o/r/git/refs"):
            self.assertFalse(train.idempotent("POST", path, {}), path)

    def test_a_secondary_limit_is_not_resent_at_once(self):
        limited = (403, {"message": "You have exceeded a secondary rate limit."})
        reader = self.reader([limited, (200, {})])
        with mock.patch.object(train.time, "sleep"):
            self.assertEqual(reader.request("GET", "repos/o/r/pulls/1"), limited)
        self.assertEqual(reader.calls, 1)
        self.assertTrue(train.transient_error(RuntimeError("GET x: 403 {'message': 'You have exceeded a secondary rate limit.'}")))

    def test_a_status_at_the_end_of_an_error_is_read(self):
        # 8 Dec chaos run: "reading .github/CODEOWNERS: 502" ended the loop.
        self.assertTrue(train.transient_error(RuntimeError("reading .github/CODEOWNERS: 502")))
        self.assertFalse(train.transient_error(RuntimeError("reading .github/CODEOWNERS: 404")))

    def run_loop(self, *errors):
        """Every tick fails: the nth with errors[n], then the last one.
        self.ticks keeps the tick times when the loop raises."""
        self.ticks, clock = [], Clock()
        ticks = self.ticks

        def tick(*a, **k):
            ticks.append(clock.now)
            raise errors[min(len(ticks), len(errors)) - 1]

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
            mock.patch.object(train.time, "sleep", clock.sleep),
            mock.patch.object(train.time, "monotonic", clock.monotonic),
            mock.patch("sys.stdout"),
        ):
            out = train.run_cmd(train.parse_args(["tick", "--loop-minutes", "60"]))
        return out, ticks

    def test_timeouts_every_tick_never_end_the_loop(self):
        out, ticks = self.run_loop(TimeoutError("timed out"))
        self.assertEqual(out, 0)
        self.assertGreater(len(ticks), train.MAX_FAILED_TICKS)

    def test_a_5xx_every_tick_never_ends_the_loop(self):
        out, ticks = self.run_loop(RuntimeError("GET repos/o/r/commits/x: 502 <html>bad gateway</html>"))
        self.assertEqual(out, 0)
        self.assertGreater(len(ticks), train.MAX_FAILED_TICKS)

    def test_a_refusal_still_stops_the_loop(self):
        with self.assertRaises(RuntimeError):
            self.run_loop(RuntimeError("GET repos/o/r/branches/dev: 401 Bad credentials"))

    # Review of #7630 (F1): GraphQL answers a timed-out query with a 200
    # and this text; and timeouts counted toward the stop.
    GRAPHQL_TIMEOUT = RuntimeError(
        "GraphQL errors: [{'message': 'Something went wrong while executing your query. This may be the"
        " result of a timeout, or it could be a GitHub bug. Please include `C1A2:3B4C` when reporting"
        " this issue.'}]"
    )
    REFUSAL = RuntimeError("GET repos/o/r/branches/dev: 401 Bad credentials")

    def test_a_graphql_timeout_is_transient(self):
        self.assertTrue(train.transient_error(self.GRAPHQL_TIMEOUT))
        out, ticks = self.run_loop(self.GRAPHQL_TIMEOUT)
        self.assertEqual(out, 0)
        self.assertGreater(len(ticks), train.MAX_FAILED_TICKS)

    def test_only_failures_that_are_not_transient_count_to_the_stop(self):
        timeout = TimeoutError("timed out")
        # Two timeouts, then a refusal: one strike, the loop goes on.
        out, ticks = self.run_loop(timeout, timeout, self.REFUSAL, timeout)
        self.assertEqual(out, 0)
        self.assertGreater(len(ticks), train.MAX_FAILED_TICKS)
        # Refusals with timeouts between them: it stops on the third refusal.
        with self.assertRaises(RuntimeError):
            self.run_loop(self.REFUSAL, timeout, self.REFUSAL, timeout, self.REFUSAL)
        self.assertEqual(len(self.ticks), 5)


class B7InfraNeverEvictsAGreenMember(unittest.TestCase):
    """A single-member rollup got one retry and one requeue whatever the
    class; a second infra red evicted it with train:red."""

    def test_an_infra_red_after_the_retry_is_retried_not_evicted(self):
        red = [fx.run("Backend Tests Pass", "FAILURE")] + fx.green()[1:]
        rollup = fx.rollup_node(9006, [(1, fx.sha(1))], checks=red, retries=1, retried_at="2026-11-26T09:00:00Z")
        act = action(plan_one([rollup], [fx.pr_node(1)], failures={9006: "infra"}), 9006)
        self.assertEqual(act["action"], "retry")

    def test_a_second_infra_queue_red_is_requeued_not_evicted(self):
        rollup = fx.rollup_node(9007, [(1, fx.sha(1))], removals=2, removals_seen=1, requeues=1,
                                actor={"__typename": "Bot", "login": "github-merge-queue"})
        act = action(plan_one([rollup], [fx.pr_node(1)], failures={9007: "infra"}), 9007)
        self.assertEqual(act["action"], "requeue")

    def test_infra_past_its_tries_parks_the_member_never_red(self):
        red = [fx.run("Backend Tests Pass", "FAILURE")] + fx.green()[1:]
        rollup = fx.rollup_node(9008, [(1, fx.sha(1))], checks=red, retries=train.INFRA_TRIES,
                                retried_at="2026-11-26T09:00:00Z")
        result = plan_one([rollup], [fx.pr_node(1)], failures={9008: "infra"})
        self.assertEqual(action(result, 9008)["action"], "park")
        app = fx.FakeGitHub({})
        train.execute(result, train.Live("o/r", app, fx.FakeGitHub({}), fx.cfg()), {})
        labels = [b["labels"] for m, p, b in app.calls if p.endswith("/labels") and m == "POST"]
        self.assertEqual(labels, [[train.HOLD_LABEL]])

    def test_split_halves_carry_the_infra_tries_spent(self):
        # Review of #7630 (F3): halves started at 0, so a hanging test that
        # times out every run was retried INFRA_TRIES times at every level.
        members = [{"number": n, "head_sha": fx.sha(n), "branch": "b", "title": "t"} for n in range(1, 5)]
        rollup = {**train.new_manifest(fx.DEV, members), "retries": train.INFRA_TRIES}
        retries, levels = 0, 0
        while True:
            act = train.on_red(rollup, "infra")
            if act["action"] == "retry":
                retries += 1
                rollup["retries"] += 1
                continue
            if act["action"] != "split":
                break
            levels += 1
            half = [m for m in members if m["number"] in act["halves"][0]]
            rollup = {**train.new_manifest(fx.DEV, half, rollup["id"]), "infra_tries": act.get("infra_tries", 0)}
        # One infra retry per half (the single member's too, then parked),
        # not INFRA_TRIES at each level.
        self.assertEqual((act["action"], act["pr"]), ("park", 1))
        self.assertEqual((levels, retries), (2, 2))
        # A red that is not infra still gets a half's own one re-run.
        half = train.new_manifest(fx.DEV, members[:2], "p", train.INFRA_TRIES - 1)
        self.assertEqual(half["infra_tries"], train.INFRA_TRIES - 1)
        self.assertEqual(train.on_red(half, "red")["action"], "retry")

    def test_execute_opens_the_halves_with_the_tries_spent(self):
        red = [fx.run("Backend Tests Pass", "FAILURE")] + fx.green()[1:]
        node = fx.rollup_node(9010, [(1, fx.sha(1)), (2, fx.sha(2))], checks=red, retries=train.INFRA_TRIES,
                              retried_at="2026-11-26T09:00:00Z")
        result = plan_one([node], [fx.pr_node(1), fx.pr_node(2)], failures={9010: "infra"})
        opened = []

        class Recorder(train.Live):
            def open_rollup(self, members, parent=None, infra_tries=0):
                opened.append(([m["number"] for m in members], infra_tries))

        train.execute(result, Recorder("o/r", fx.FakeGitHub({}), fx.FakeGitHub({}), fx.cfg()), {})
        self.assertEqual(opened, [([1], train.INFRA_TRIES - 1), ([2], train.INFRA_TRIES - 1)])

    def test_a_cancelled_run_of_another_workflow_is_not_infra(self):
        class Reader(train.GitHub):
            def send(self, method, path, body=None, raw=False):
                if "/jobs" in path:
                    run = int(path.split("/runs/")[1].split("/")[0])
                    names = ["pytest shard 1", "Backend Tests Pass"] if run == 1 else ["integrity"]
                    return 200, {"jobs": [{"id": run * 10 + i, "name": n, "conclusion": "cancelled"}
                                          for i, n in enumerate(names)]}
                return 200, {"workflow_runs": [
                    {"id": 1, "conclusion": "failure", "workflow_id": 1, "created_at": "2026-12-08T10:00:00Z", "head_repository": {"full_name": "o/r"}},
                    {"id": 2, "conclusion": "cancelled", "workflow_id": 2, "created_at": "2026-12-08T10:00:00Z", "head_repository": {"full_name": "o/r"}},
                    {"id": 3, "conclusion": "cancelled", "workflow_id": 1, "created_at": "2026-12-08T09:00:00Z", "head_repository": {"full_name": "o/r"}},
                ]}

        reader = Reader("t", "o/r")
        runs = reader.failed_runs({"head_sha": "a", "number": 5}, "checks")
        self.assertEqual([r["id"] for r in runs], [1, 2], "an older run of the same workflow decides nothing")
        reader.failed_jobs(runs, fx.REQUIRED)
        self.assertEqual(reader.required_run_ids, {1}, "the integrity run makes no required check")


class B1StartupFailureNeverWaitsForever(unittest.TestCase):
    """A startup_failure run makes no check run: its required check stayed
    missing, red_signal returned None for ever and the rollup held a slot."""

    RUNS = [
        {"name": "Python lint", "status": "completed", "conclusion": "startup_failure", "updated_at": "2026-12-08T10:00:00Z"},
        {"name": "Backend CI", "status": "completed", "conclusion": "success", "updated_at": "2026-12-08T10:40:00Z"},
    ]

    def test_finished_runs_with_a_missing_check_are_stalled(self):
        since = train.iso_seconds("2026-12-08T10:40:00Z")  # the last required check finished
        self.assertIn("Python lint", train.stalled(self.RUNS, train.iso_seconds("2026-12-08T11:20:00Z"), since))
        self.assertIsNone(train.stalled(self.RUNS, train.iso_seconds("2026-12-08T10:50:00Z"), since), "too soon")
        running = self.RUNS + [{"name": "E2E CI", "status": "in_progress", "updated_at": "2026-12-08T10:00:00Z"}]
        self.assertIsNone(train.stalled(running, train.iso_seconds("2026-12-08T11:20:00Z"), since), "a run can still report")
        self.assertIsNone(train.stalled([], train.iso_seconds("2026-12-08T11:20:00Z")), "no run yet")

    def test_a_body_edit_run_does_not_reset_the_clock(self):
        # ask_approval edits the body every 30 min; that starts other runs.
        edited = self.RUNS + [{"name": "Test integrity", "status": "completed", "conclusion": "success",
                               "updated_at": "2026-12-08T11:15:00Z"}]
        since = train.iso_seconds("2026-12-08T10:40:00Z")
        self.assertIsNotNone(train.stalled(edited, train.iso_seconds("2026-12-08T11:20:00Z"), since))

    def test_with_no_check_finished_the_clock_starts_at_the_first_run(self):
        # Review of #7630 (F2): no required check finished and no
        # startup_failure read as epoch 0: a fresh rollup was stalled at once.
        runs = [
            {"name": "Backend CI", "status": "completed", "conclusion": "success",
             "created_at": "2026-12-08T10:00:00Z", "updated_at": "2026-12-08T10:05:00Z"},
            {"name": "Test integrity", "status": "completed", "conclusion": "success",
             "created_at": "2026-12-08T10:25:00Z", "updated_at": "2026-12-08T10:26:00Z"},  # a body edit
        ]
        self.assertIsNone(train.stalled(runs, train.iso_seconds("2026-12-08T10:10:00Z")), "a fresh head")
        self.assertIsNotNone(train.stalled(runs, train.iso_seconds("2026-12-08T10:31:00Z")),
                             "an edit run does not reset the clock")
        no_time = [{**r, "created_at": None} for r in runs]
        self.assertIsNone(train.stalled(no_time, train.iso_seconds("2026-12-08T11:30:00Z")), "no time: not stalled")

    def test_a_stalled_rollup_with_no_red_is_rebuilt(self):
        checks = [fx.run("Backend Tests Pass"), fx.run("E2E Tests Pass")]  # lint: startup_failure
        rollup = fx.rollup_node(9001, [(1, fx.sha(1))], checks=checks)
        self.assertTrue(train.stalled_candidate(train.rollup_view(rollup, fx.cfg(), fx.REQUIRED)))
        act = action(plan_one([rollup], [fx.pr_node(1)], stalled={9001: "lint never started"}), 9001)
        self.assertEqual((act["action"], act["drop"]), ("rebuild", []))

    def test_a_red_next_to_a_stalled_check_is_acted_on(self):
        checks = [fx.run("Backend Tests Pass", "FAILURE"), fx.run("E2E Tests Pass")]  # lint: startup_failure
        rollup = fx.rollup_node(9002, [(1, fx.sha(1)), (2, fx.sha(2))], checks=checks)
        act = action(plan_one([rollup], [fx.pr_node(1), fx.pr_node(2)], stalled={9002: "lint never started"},
                              failures={9002: "test"}), 9002)
        self.assertEqual(act["action"], "split")


class B2CancelledRunsAreReRun(unittest.TestCase):
    """failed_runs kept conclusion == "failure" only: a cancelled or timed
    out run was never re-run, and its red counted after the 3 h wait."""

    def test_failed_runs_keeps_cancelled_and_timed_out(self):
        class Reader(train.GitHub):
            def send(self, method, path, body=None, raw=False):
                return 200, {"workflow_runs": [
                    {"id": 1, "conclusion": "cancelled", "head_sha": "a", "workflow_id": 1, "head_repository": {"full_name": "o/r"}},
                    {"id": 2, "conclusion": "timed_out", "head_sha": "a", "workflow_id": 2, "head_repository": {"full_name": "o/r"}},
                    {"id": 3, "conclusion": "startup_failure", "head_sha": "a", "workflow_id": 3, "head_repository": {"full_name": "o/r"}},
                ]}

        runs = Reader("t", "o/r").failed_runs({"head_sha": "a", "number": 5}, "checks")
        self.assertEqual([r["id"] for r in runs], [1, 2])


class B5RemovalsPastTwentyEvents(unittest.TestCase):
    """timelineItems(last: 20) capped the count of removals: with 20 queue
    events a new red removal pushed an old one out and read as nothing; the
    red rollup was enqueued again for ever."""

    def test_a_new_removal_at_the_window_edge_is_seen(self):
        def removed(minute):
            return {"__typename": "RemovedFromMergeQueueEvent", "reason": "failed_checks",
                    "createdAt": f"2026-12-08T10:{minute:02d}:00Z",
                    "actor": {"__typename": "Bot", "login": "github-merge-queue"}}

        added = {"__typename": "AddedToMergeQueueEvent"}
        events = [e for i in range(11) for e in (added, removed(i))]
        members = [(1, fx.sha(1)), (2, fx.sha(2))]
        node = fx.rollup_node(9005, members, removals_seen=10, requeues=1)
        manifest = train.parse_manifest(node["body"])
        manifest["removal_seen_at"] = "2026-12-08T10:09:00Z"  # the 10th removal
        node["body"] = train.render_manifest(manifest)
        node["timelineItems"] = {"nodes": events[-20:]}  # 10 removals in view, the newest unseen
        self.assertEqual(train.rollup_view(node, fx.cfg(), fx.REQUIRED)["removals"], 10)
        act = action(plan_one([node], [fx.pr_node(1), fx.pr_node(2)], failures={9005: "red"}), 9005)
        self.assertEqual(act["action"], "split")


class B8NoSecondSplit(unittest.TestCase):
    """execute opens a split's halves, then closes the parent; a failure in
    between (or a second loop) left the parent open, and the next tick split
    it again: each member in two open rollups."""

    def test_a_parent_with_open_halves_is_closed_not_split(self):
        red = [fx.run("Backend Tests Pass", "FAILURE")] + fx.green()[1:]
        parent = fx.rollup_node(9008, [(n, fx.sha(n)) for n in (1, 2, 3, 4)], checks=red, retries=1,
                                retried_at="2026-11-26T09:00:00Z")
        half = fx.rollup_node(9009, [(1, fx.sha(1)), (2, fx.sha(2))])
        manifest = train.parse_manifest(half["body"])
        manifest["parent"] = "r9008"
        half["body"] = train.render_manifest(manifest)
        members = [fx.pr_node(n) for n in (1, 2, 3, 4)]
        result = plan_one([parent, half], members, failures={9008: "test"})
        act = action(result, 9008)
        self.assertEqual((act["action"], act["drop"]), ("rebuild", []))
        self.assertEqual(result["batches"], [[3, 4]], "only the members no half holds re-batch")


class B3AlreadyDoneIsDone(unittest.TestCase):
    """A dequeue of a rollup GitHub already landed or removed raised, and
    skipped the whole close; so did an enqueue that a timed-out call had
    already made."""

    class App(fx.FakeGitHub):
        def __init__(self, message):
            super().__init__({})
            self.message = message

        def graphql(self, query, **variables):
            super().graphql(query, **variables)
            raise RuntimeError(f"GraphQL errors: [{{'message': '{self.message}'}}]")

    def test_close_goes_on_when_the_rollup_left_the_queue(self):
        app = self.App("Pull request is not in the merge queue")
        live = train.Live("o/r", app, fx.FakeGitHub({}), fx.cfg())
        live.close({"number": 7, "id": "PR_7", "in_queue": True, "branch": "b", "head_sha": None}, "why")
        self.assertIn(("PATCH", "repos/o/r/pulls/7", {"state": "closed"}), app.calls)

    def test_an_enqueue_already_made_is_done(self):
        app = self.App("Pull request is already in the merge queue")
        live = train.Live("o/r", app, fx.FakeGitHub({}), fx.cfg())
        live.enqueue({"id": "PR_7", "head_sha": fx.sha(7)})

    def test_another_graphql_error_still_raises(self):
        app = self.App("Something else")
        live = train.Live("o/r", app, fx.FakeGitHub({}), fx.cfg())
        with self.assertRaises(RuntimeError):
            live.enqueue({"id": "PR_7", "head_sha": fx.sha(7)})


class B10UnlabelledRollupIsClosed(unittest.TestCase):
    """open_rollup created the pull request, then its label write failed:
    rollups_query lists rollups by label, so no tick saw it again."""

    def test_a_failed_label_write_closes_the_rollup(self):
        class App(fx.FakeGitHub):
            def request(self, method, path, body=None, raw=False):
                self.calls.append((method, path, body))
                if path.endswith("/merges"):
                    return 201, {"sha": fx.sha(77), "commit": {"verification": {"verified": True}},
                                 "committer": {"login": "web-flow"},
                                 "author": {"login": fx.APP + "[bot]", "type": "Bot"}}
                if path.endswith("/pulls") and method == "POST":
                    return 201, {"number": 900, "node_id": "PR_900", "head": {"sha": fx.sha(77)}}
                if path.endswith("/900/labels") and method == "POST":
                    return 502, "bad gateway"
                if path.endswith("/branches/dev"):
                    return 200, {"commit": {"sha": fx.DEV}}
                return (204, None) if method == "DELETE" else (201, {})

        app = App({})
        live = train.Live("o/r", app, fx.FakeGitHub({}), fx.cfg(train_login=fx.APP))
        members = [train.member_view(fx.pr_node(n), fx.REQUIRED, fx.APP) for n in (1, 2, 3)]
        with self.assertRaises(RuntimeError):
            live.open_rollup(members)
        self.assertIn(("PATCH", "repos/o/r/pulls/900", {"state": "closed"}), app.calls)


    def test_a_create_that_timed_out_after_github_opened_it_is_closed(self):
        class App(fx.FakeGitHub):
            def request(self, method, path, body=None, raw=False):
                self.calls.append((method, path, body))
                if path.endswith("/merges"):
                    return 201, {"sha": fx.sha(77)}
                if path.endswith("/pulls") and method == "POST":
                    raise TimeoutError("timed out")  # GitHub opened #901 anyway
                if "/pulls?head=" in path:
                    return 200, [{"number": 901, "node_id": "PR_901"}]
                if path.endswith("/branches/dev"):
                    return 200, {"commit": {"sha": fx.DEV}}
                return (204, None) if method == "DELETE" else (201, {})

        app = App({})
        live = train.Live("o/r", app, fx.FakeGitHub({}), fx.cfg(train_login=fx.APP))
        members = [train.member_view(fx.pr_node(n), fx.REQUIRED, fx.APP) for n in (1, 2, 3)]
        with mock.patch.object(train.merge_chain, "signed_by", lambda *a: True), self.assertRaises(TimeoutError):
            live.open_rollup(members)
        self.assertIn(("PATCH", "repos/o/r/pulls/901", {"state": "closed"}), app.calls)


class B6MarkersPastFiftyComments(unittest.TestCase):
    """comments(last: 50): 50 newer comments hid the solo marker, and the
    train sent the same head alone again."""

    def test_an_old_solo_marker_is_read_over_rest(self):
        node = fx.pr_node(11, files=(".github/workflows/x.yml",))
        others = [{"databaseId": 100 + i, "body": "bot", "author": {"__typename": "Bot", "login": "x"}} for i in range(50)]
        node["comments"] = {"totalCount": 51, "nodes": others}
        marker = {"id": 1, "body": f"sent alone\n\n<!-- devflow-train:solo pr=11 sha={fx.sha(11)} -->",
                  "user": {"login": fx.APP + "[bot]", "type": "Bot"}}

        class Reader(train.GitHub):
            def send(self, method, path, body=None, raw=False):
                return 200, [marker] + [{"id": c["databaseId"], "body": "bot", "user": {"login": "x[bot]", "type": "Bot"}} for c in others]

        data = fx.data(admitted=[node])
        Reader("t", "o/r").attach_old_comments(data)
        m = train.member_view(node, fx.REQUIRED, fx.APP)
        self.assertEqual(m["solo_sha"], fx.sha(11))
        self.assertNotIsInstance(train.exclusion(m, fx.cfg(), {}, fx.DEV), train.Alone)


class B4TheRealReasonIsNamed(unittest.TestCase):
    """needs_checks skips the check read for a pull request a later rule
    holds; the status then said "checks not green: ...=missing"."""

    def test_a_changelog_edit_is_named(self):
        node = fx.pr_node(12, files=("CHANGELOG.md",))
        del node["_check_runs"]  # not read: needs_checks says a later rule holds it
        why = plan_one([], [node])["excluded"][12]
        self.assertIn("CHANGELOG.md", why)


class B9HeldSinceTheReadIsLeftOut(unittest.TestCase):
    """A person added train:hold between the tick's read and the build: the
    train merged the held pull request into the rollup."""

    def test_a_member_held_since_the_read_is_not_merged(self):
        class Reader(fx.FakeGitHub):
            def graphql(self, query, **variables):
                super().graphql(query, **variables)
                return {"repository": {
                    "pr1": {"headRefOid": fx.sha(1), "labels": {"nodes": []}},
                    "pr2": {"headRefOid": fx.sha(2), "labels": {"nodes": [{"name": "train:hold"}]}},
                }}

        app = fx.FakeGitHub({
            ("GET", "repos/o/r/branches/dev"): (200, {"commit": {"sha": fx.DEV}}),
            ("POST", "repos/o/r/merges"): (201, {"sha": fx.sha(77)}),
            ("POST", "repos/o/r/pulls"): (201, {"number": 900, "node_id": "PR_900", "head": {"sha": fx.sha(77)}}),
        })
        live = train.Live("o/r", app, Reader({}), fx.cfg(train_login=fx.APP, min_batch=1))
        members = [train.member_view(fx.pr_node(n), fx.REQUIRED, fx.APP) for n in (1, 2)]
        with mock.patch.object(train.merge_chain, "signed_by", lambda *a: True):
            live.open_rollup(members)
        merged = [b["head"] for m, p, b in app.calls if p.endswith("/merges")]
        self.assertEqual(merged, [fx.sha(1)])


class B11MoreCandidatesThanSearchReturns(unittest.TestCase):
    """GitHub search returns at most 1,000 results (MAX_PAGES pages). With a
    bigger backlog of approved pull requests pages() raised in gather, so
    every tick failed and the loop ended (chaos: 1,000 pull requests a day).
    The candidate read now splits by creation time and misses none."""

    def test_gather_reads_every_candidate_past_the_cap(self):
        created = {n: train.SEARCH_EPOCH + n * 60 for n in range(1, 2501)}  # 2,500 approved
        queries = []

        class Reader(train.GitHub):
            def send(self, method, path, body=None, raw=False):
                query, variables = body["query"], body["variables"]
                if "search(" in query:
                    q = variables["q"]
                    queries.append(q)
                    lo, hi = (train.iso_seconds(x.replace("+00:00", "Z")) for x in
                              q.split("created:")[1].split(".."))
                    hits = sorted(n for n, t in created.items() if lo <= t <= hi)
                    start = int(variables.get("after") or 0)
                    window = hits[:train.SEARCH_CAP]  # GitHub serves 1,000 at most
                    page = window[start:start + train.PAGE_SIZE]
                    return 200, {"data": {"search": {
                        "issueCount": len(hits),
                        "pageInfo": {"hasNextPage": start + train.PAGE_SIZE < len(window),
                                     "endCursor": str(start + train.PAGE_SIZE)},
                        "nodes": [{"number": n, "headRefName": "feat/x"} for n in page]}}}
                if "pullRequests(" in query:
                    return 200, {"data": {"repository": {"pullRequests": {
                        "pageInfo": {"hasNextPage": False, "endCursor": None}, "nodes": []}}}}
                return 200, {"data": {"repository": {"dev": {"target": {"oid": fx.DEV}}, "mergeQueue": None}}}

        with mock.patch("sys.stdout"):
            data = Reader("t", "o/r").gather()
        numbers = sorted(n["number"] for n in data["repository"]["admitted"]["nodes"])
        self.assertEqual(numbers, list(range(1, 2501)), "every candidate, none twice")
        self.assertTrue(all("created:" in q for q in queries))


class B12SoloThatLeftTheQueueIsSentAgain(unittest.TestCase):
    """8 Dec 2026: #7457, #7395, #7135 and #6897 were sent alone once per
    head, left the queue without landing (a wipe, a person's dequeue) and
    were never sent again: approved, mergeable and green, they sat out."""

    def solo(self, events, sends=1, number=21):
        node = fx.pr_node(number, files=(".github/workflows/x.yml",))  # a floor path: goes alone
        node["comments"] = {"nodes": [
            fx.comment_by_train(f"sent alone\n\n<!-- devflow-train:solo pr={number} sha={fx.sha(number)} -->", i)
            for i in range(sends)]}
        node["timelineItems"] = {"nodes": events}
        return node

    ADDED = {"__typename": "AddedToMergeQueueEvent"}

    def removed(self, reason, actor="User"):
        return {"__typename": "RemovedFromMergeQueueEvent", "reason": reason, "createdAt": "2026-12-08T10:55:05Z",
                "actor": {"__typename": actor, "login": "someone"}}

    def test_a_solo_wiped_from_the_queue_is_sent_again(self):
        result = plan_one([], [self.solo([self.ADDED])])
        self.assertEqual([e["pr"] for e in result["solo"]], [21])

    def test_a_solo_a_person_dequeued_is_sent_again(self):
        result = plan_one([], [self.solo([self.ADDED, self.removed("manual")])])
        self.assertEqual([e["pr"] for e in result["solo"]], [21])

    def test_an_infra_or_unexplained_queue_red_is_sent_again(self):
        for cls in ("infra", "red"):
            node = self.solo([self.ADDED, self.removed("failed_checks", "Bot")])
            result = plan_one([], [node], solo_red={21: {"class": cls, "runs": []}})
            self.assertEqual([e["pr"] for e in result["solo"]], [21], cls)
            self.assertEqual(result["solo_red"], [], cls)

    def test_its_own_queue_red_gets_train_red_once(self):
        node = self.solo([self.ADDED, self.removed("failed_checks", "Bot")])
        result = plan_one([], [node], solo_red={21: {"class": "test", "runs": []}})
        self.assertEqual(result["solo"], [])
        self.assertEqual([e["pr"] for e in result["solo_red"]], [21])
        app = fx.FakeGitHub({})
        train.execute(result, train.Live("o/r", app, fx.FakeGitHub({}), fx.cfg()), {})
        self.assertIn(("POST", "repos/o/r/issues/21/labels", {"labels": [train.RED_LABEL]}), app.calls)

    # Review of #7630 (F4): the solo's queue runs were read from the newest
    # 100 merge_group runs only. Off that page, no job read as infra and a
    # red of its own was sent again.
    LISTING = "repos/o/r/actions/runs?event=merge_group&per_page=100&page="

    @staticmethod
    def others(n, start):
        return [{"id": start + i, "conclusion": "success", "created_at": "2026-12-08T11:00:00Z",
                 "head_sha": fx.sha(start + i), "head_branch": f"gh-readonly-queue/dev/pr-9-{fx.sha(start + i)}",
                 "workflow_id": start + i} for i in range(n)]

    def solo_tick(self, pages):
        node = self.solo([self.ADDED, self.removed("failed_checks", "Bot")])
        routes = [(self.LISTING + str(i), {"workflow_runs": runs}) for i, runs in enumerate(pages, 1)]
        routes += [
            ("repos/o/r/actions/runs/700/jobs", {"jobs": [
                {"id": 7, "name": "backend / pytest shard 1", "conclusion": "failure"},
                {"id": 8, "name": "backend / Backend Tests Pass", "conclusion": "failure"}]}),
            ("repos/o/r/actions/jobs/", "FAILED tests/test_x.py::test_y\nRetry of 1 failed test(s)\nFAILED again\n"),
        ]
        reader = fx.RedReader(fx.data(admitted=[node]), routes)
        with mock.patch("sys.stdout"):
            return train.tick(reader, fx.REQUIRED, fx.cfg(), None), reader

    def test_its_queue_runs_are_read_past_the_first_page(self):
        own = {"id": 700, "conclusion": "failure", "created_at": "2026-12-08T10:50:00Z", "head_sha": fx.sha(700),
               "head_branch": f"gh-readonly-queue/dev/pr-21-{fx.sha(9000)}", "workflow_id": 1,
               "path": ".github/workflows/backend-queue-ci.yml", "head_repository": {"full_name": "o/r"}}
        out, reader = self.solo_tick([self.others(100, 1000), self.others(99, 2000) + [own], self.others(100, 3000)])
        self.assertEqual([e["pr"] for e in out["solo_red"]], [21], "a red of its own: train:red")
        self.assertEqual(out["solo"], [])
        self.assertEqual(sum(p.startswith(self.LISTING) for p in reader.paths), 3, "stops past its runs")

    def test_runs_not_found_are_not_infra(self):
        pages = [self.others(100, 1000 * (i + 1)) for i in range(train.QUEUE_RUN_PAGES)]
        out, reader = self.solo_tick(pages)
        self.assertEqual((out["solo"], out["solo_red"]), ([], []), "not sent again, not blamed")
        self.assertEqual(out["excluded"][21], train.SOLO_RED_UNREAD)
        self.assertEqual(sum(p.startswith(self.LISTING) for p in reader.paths), train.QUEUE_RUN_PAGES)

    def test_resends_are_bounded(self):
        node = self.solo([self.ADDED], sends=train.SOLO_TRIES)
        result = plan_one([], [node])
        self.assertEqual(result["solo"], [])
        self.assertEqual(result["excluded"][21], train.SOLO_SENT)


if __name__ == "__main__":
    unittest.main()
