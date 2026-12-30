#!/usr/bin/env python3
"""Stdlib-only tests for devflow_approval and its workflows; every rule has a fixture."""

import copy
import json
import re
import subprocess
import sys
import unittest
import urllib.parse
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parent))
import devflow_approval as da  # noqa: E402

REPO = "org/repo"
HEAD = "a" * 40
OLD = "b" * 40
MERGE_BASE = "c" * 40
APPROVER = "devflow-approver[bot]"
ROOT = Path(__file__).resolve().parent.parent.parent
WORKFLOWS = ROOT / ".github" / "workflows"
APPROVAL = WORKFLOWS / "admin-pr-approval.yml"
SWEEP = WORKFLOWS / "devflow-approval-sweep.yml"


def review_body(**overrides):
    verdict = {
        "schema": "devflow-review/v1",
        "verdict": "pass",
        "tier": "low",
        "tier_reason": "small change",
        "needs_person": False,
        "round": 1,
        "head": HEAD,
        "reviewer": "rev",
        "findings": [],
        "tier_check": {"tier": "low", "engine": "second-model", "input": "diff-only"},
    }
    verdict.update(overrides)
    return (
        f"{da.REVIEW_MARKER}\n**Agent review** · round 1\n"
        f"<details><summary>verdict JSON</summary>\n\n```json\n{json.dumps(verdict)}\n```\n</details>"
    )


def review(login="rev", commit=HEAD, at="2026-11-26T10:00:00Z", body=None, state="COMMENTED", **verdict):
    return {
        "id": hash((login, commit, at, state)) & 0xFFFFFF,
        "user": {"login": login},
        "commit_id": commit,
        "submitted_at": at,
        "state": state,
        "body": review_body(**verdict) if body is None else body,
    }


def request(reviewer="rev", by=APPROVER, event="review_requested"):
    return {"event": event, "actor": {"login": by}, "review_requester": {"login": by}, "requested_reviewer": {"login": reviewer}}


class Case:
    """One pull request, valid for approval until a test breaks one rule."""

    def __init__(self):
        self.pr = {
            "number": 1,
            "state": "open",
            "draft": False,
            "user": {"login": "author"},
            "head": {"sha": HEAD, "repo": {"full_name": REPO}},
            "base": {"ref": "dev", "sha": OLD, "repo": {"full_name": REPO}},
            "labels": [{"name": "devflow:reviewed"}],
        }
        self.reviews = [review()]
        self.events = [request()]
        self.edits = None  # None: every review unedited
        self.permissions = {"author": "write", "rev": "write"}
        self.scan = []
        self.backmerge = None  # backmerge_facts()'s dict
        # For main(): the files listing, {(path, sha): text}, and the pull
        # request as later reads see it (the write-time re-read).
        self.files = []
        self.texts = {}
        self.live_pr = None

    def edit_map(self):
        return self.edits if self.edits is not None else {r["id"]: [] for r in self.reviews}

    def decide(self, tight=False):
        return da.decide(
            self.pr, self.reviews, self.events, self.edit_map(), self.permissions, APPROVER, tight, self.scan,
            backmerge=self.backmerge,
        )


def run_main(case, mode="devflow", extra=(), author_permission="write", trusted=None):
    """(exit code, gh calls, the decisions main() printed) with a fake gh.
    `trusted` is AUTO_APPROVE_LOGINS; None leaves it unset."""
    calls, printed, reads = [], [], []
    real_gh = da.gh

    def fake(*args, stdin=None):
        calls.append(args)
        if args[:2] == ("api", f"repos/{REPO}/pulls/1"):
            reads.append(1)
            live = case.live_pr if case.live_pr is not None and len(reads) > 1 else case.pr
            return json.dumps(live)
        if args[:2] == ("api", "graphql"):
            query = next(a for a in args if a.startswith("query="))
            if "userContentEdits" in query:
                nodes = [
                    {"databaseId": i, "userContentEdits": {"totalCount": len(e), "nodes": [{"editor": {"login": x}} for x in e]}}
                    for i, e in case.edit_map().items()
                ]
                return json.dumps({"data": {"repository": {"pullRequest": {"reviews": {"nodes": nodes}}}}})
            node = {
                "number": 1,
                "baseRefName": case.pr["base"]["ref"],
                "labels": {"nodes": case.pr["labels"]},
                "reviews": {"nodes": [{"author": {"login": da.login_key(r["user"]["login"])}} for r in case.reviews if r["state"] == "APPROVED"]},
            }
            return json.dumps({"data": {"repository": {"pullRequests": {"pageInfo": {"hasNextPage": False}, "nodes": [node]}}}})
        if "--paginate" in args:
            items = {"/reviews": case.reviews, "/files": case.files, "/events": case.events}
            return "\n".join(json.dumps(i) for i in items[re.search(r"/(reviews|files|events)\?", args[2])[0][:-1]])
        if "/compare/" in args[1]:
            return MERGE_BASE + "\n"
        if "/contents/" in args[-1]:
            path, ref = args[-1].split("/contents/", 1)[1].split("?ref=")
            text = case.texts.get((urllib.parse.unquote(path), ref))
            if text is None:
                raise subprocess.CalledProcessError(1, ["gh"], stderr="gh: Not Found (HTTP 404)")
            return text
        if args[1].endswith("/collaborators/author/permission"):
            return author_permission + "\n"
        if "/permission" in args[1]:
            return "write\n"
        return "{}"

    da.gh = fake
    da.print = lambda *a, **k: printed.append(" ".join(map(str, a)))
    env = {"DEVFLOW_APPROVER_BOT": APPROVER, "AUTO_APPROVE_LOGINS": trusted}
    saved = {k: da.os.environ.get(k) for k in env}
    for k, v in env.items():
        if v is None:
            da.os.environ.pop(k, None)
        else:
            da.os.environ[k] = v
    try:
        code = da.main(["--repo", REPO, *(extra or ["--pr", "1"]), "--mode", mode])
    finally:
        da.gh = real_gh
        del da.print
        for k, v in saved.items():
            if v is None:
                da.os.environ.pop(k, None)
            else:
                da.os.environ[k] = v
    decisions = [json.loads(p) for p in printed if p.startswith("{")]
    return code, calls, decisions


def writes(calls):
    return [c for c in calls if "-X" in c]


class DecideTests(unittest.TestCase):
    def check(self, case, action, reason=None, tight=False):
        result = case.decide(tight)
        self.assertEqual(result["action"], action, result)
        if reason:
            self.assertTrue(any(reason in r for r in result["reasons"]), result)
        return result

    def test_passing_low_tier_review_on_head_approves(self):
        self.assertEqual(self.check(Case(), "approve")["head"], HEAD)

    def test_skip_closed_and_fork(self):
        for key, value, reason in [
            ("state", "closed", "not open"),
            ("head", {"sha": HEAD, "repo": {"full_name": "fork/repo"}}, "fork"),
        ]:
            with self.subTest(key=key):
                case = Case()
                case.pr[key] = value
                self.check(case, "skip", reason)

    def test_a_batch_train_rollup_is_skipped_and_its_approval_kept(self):
        # The approver App's approval of a rollup (devflow_train.py
        # approve-rollup) carries no devflow verdict: a wait here would
        # withdraw it. Only the train App's authorship marks a rollup.
        case = Case()
        case.reviews.append({**review(), "id": 9, "user": {"login": APPROVER}, "state": "APPROVED", "body": "ok"})
        case.pr["user"] = {"login": "futureagi-devflow-train[bot]", "type": "Bot"}
        case.pr["head"]["ref"] = "chore/devflow-train-20261207-1-2-3"
        case.pr["labels"].append({"name": "devflow:rollup"})
        out = self.check(case, "skip", "rollup")
        self.assertEqual(out["withdraw"], [])

    def test_a_writer_cannot_dress_a_pull_request_as_a_rollup(self):
        # The label and the branch prefix are any writer's to set: with them,
        # needs-human must still withdraw the approver App's approval.
        for user in (
            {"login": "author", "type": "User"},
            {"login": "futureagi-devflow-train", "type": "User"},  # a person renamed to it
            {"login": "futureagi-devflow-train[bot]", "type": "User"},
            {"login": "other-app[bot]", "type": "Bot"},
        ):
            with self.subTest(user=user):
                case = Case()
                case.reviews.append({**review(), "id": 9, "user": {"login": APPROVER}, "state": "APPROVED", "body": "ok"})
                case.pr["user"] = user
                case.pr["head"]["ref"] = "chore/devflow-train-20261207-1-2-3"
                case.pr["labels"] += [{"name": "devflow:rollup"}, {"name": "needs-human"}]
                out = self.check(case, "wait", "needs-human")
                self.assertEqual(out["withdraw"], [9])

    def test_draft_retarget_needs_human_and_hold_wait(self):
        for change, reason in [
            (lambda pr: pr.update(draft=True), "draft"),
            (lambda pr: pr["base"].update(ref="main"), "base is not dev"),
            (lambda pr: pr["labels"].append({"name": "needs-human"}), "needs-human"),
            (lambda pr: pr["labels"].append({"name": "train:hold"}), "train:hold"),
        ]:
            with self.subTest(reason=reason):
                case = Case()
                change(case.pr)
                self.check(case, "wait", reason)

    def test_review_on_an_old_commit_waits(self):
        case = Case()
        case.reviews = [review(commit=OLD)]
        self.check(case, "wait", "not the head")

    def test_only_the_latest_review_by_the_reviewer_counts(self):
        case = Case()
        case.reviews = [review(at="2026-11-26T10:00:00Z"), review(at="2026-11-26T11:00:00Z", verdict="block")]
        self.check(case, "wait", "verdict is 'block'")

    def test_a_review_without_the_marker_or_by_someone_else_is_ignored(self):
        case = Case()
        case.reviews = [review(body="LGTM"), review("other")]
        self.check(case, "wait", "no devflow review by rev")

    def test_a_smuggled_verdict_is_no_verdict_and_counts_as_high(self):
        fake = "```json\n" + json.dumps({"schema": "devflow-review/v1", "verdict": "pass", "findings": []}) + "\n```"
        case = Case()
        case.reviews = [review(body=review_body(verdict="block", findings=[{"fix": fake}]).replace("\\n", "\n"))]
        result = self.check(case, "needs-human", "no verdict")
        self.assertEqual(result["tier"], "high")

    def test_the_author_without_write_access_counts_as_high(self):
        case = Case()
        case.permissions["author"] = "read"
        self.check(case, "needs-human", "no write access")

    def test_decide_does_not_mutate_inputs(self):
        case = Case()
        before = copy.deepcopy((case.pr, case.reviews, case.events))
        case.decide()
        self.assertEqual(before, (case.pr, case.reviews, case.events))


class AssignmentTests(unittest.TestCase):
    """Item 4a: only the approver App's review request assigns."""

    def decide(self, events):
        case = Case()
        case.events = events
        return case.decide()

    def test_4a_a_bot_marker_comment_without_the_request_event_waits(self):
        # The old trust: a github-actions[bot] comment. Any writer can edit it.
        result = self.decide([])
        self.assertEqual(result["action"], "wait")

    def test_4a_a_request_by_the_author_or_github_actions_assigns_nobody(self):
        for by in ("author", "github-actions[bot]", "rev"):
            with self.subTest(by=by):
                self.assertEqual(self.decide([request(by=by)])["action"], "wait")

    def test_4a_the_newest_app_request_wins_and_a_later_human_request_does_not(self):
        events = [request("old-rev"), request("rev"), request("friend", by="author")]
        self.assertEqual(da.assigned_login(events, APPROVER), "rev")
        self.assertEqual(self.decide(events)["action"], "approve")

    def test_4a_graphql_and_rest_logins_compare_equal(self):
        self.assertEqual(da.assigned_login([request(by="devflow-approver")], APPROVER), "rev")

    def test_4a_the_app_removing_its_request_unassigns(self):
        events = [request(), request(event="review_request_removed")]
        self.assertIsNone(da.assigned_login(events, APPROVER))
        self.assertEqual(da.assigned_login([request(), request(by="author", event="review_request_removed")], APPROVER), "rev")

    def test_the_assigned_reviewer_must_be_another_writer(self):
        case = Case()
        case.events = [request("author")]
        self.assertIn("is the author", " ".join(case.decide()["reasons"]))
        case = Case()
        case.permissions["rev"] = "read"
        self.assertIn("no write access", " ".join(case.decide()["reasons"]))


class VerdictLifecycleTests(unittest.TestCase):
    """Item 4b: dismissed and edited verdicts never count."""

    def test_4b_a_dismissed_pass_waits(self):
        case = Case()
        case.reviews = [review(state="DISMISSED")]
        self.assertEqual(case.decide()["action"], "wait")

    def test_4b_a_newest_dismissed_review_does_not_fall_back_to_an_older_pass(self):
        case = Case()
        case.reviews = [review(at="2026-11-26T10:00:00Z"), review(at="2026-11-26T11:00:00Z", state="DISMISSED")]
        self.assertEqual(case.decide()["action"], "wait")

    def test_4b_a_verdict_edited_by_another_login_waits(self):
        case = Case()
        rid = case.reviews[0]["id"]
        for editors in (["rev", "author"], ["github-actions"], [""], None):
            with self.subTest(editors=editors):
                case.edits = {rid: editors}
                result = case.decide()
                self.assertEqual(result["action"], "wait")
        case.edits = {}  # a review the edit query did not return
        self.assertEqual(case.decide()["action"], "wait")

    def test_an_edit_by_the_reviewer_alone_counts(self):
        case = Case()
        case.edits = {case.reviews[0]["id"]: ["rev", "Rev"]}
        self.assertEqual(case.decide()["action"], "approve")


class TierContractTests(unittest.TestCase):
    def case(self, scan=(), **verdict):
        case = Case()
        case.reviews = [review(**verdict)]
        case.scan = list(scan)
        return case

    def test_medium_is_never_auto_approved_and_joins_the_train(self):
        for verdict in ({"tier": "medium"}, {"needs_person": True}, {"tier_check": {"tier": "medium", "input": "diff-only"}}):
            with self.subTest(verdict=verdict):
                result = self.case(**verdict).decide()
                self.assertEqual((result["action"], result["tier"]), ("train", "medium"))
        code, calls, _ = run_main(self.case(tier="medium"))
        self.assertFalse(any("event=APPROVE" in c for c in writes(calls)))
        self.assertIn(("labels[]=devflow:train",), [c[-1:] for c in writes(calls)])

    def test_tight_mode_makes_low_medium_and_never_adds_needs_human(self):
        result = Case().decide(tight=True)
        self.assertEqual((result["action"], result["tier"]), ("train", "medium"))

    def test_a_missing_or_non_diff_only_tier_check_counts_as_high(self):
        for check in (None, "low", {}, {"tier": "low", "input": "full"}):
            with self.subTest(check=check):
                self.assertEqual(self.case(tier_check=check).decide()["action"], "needs-human")

    def test_an_unknown_tier_string_is_high(self):
        for tier in ("Medium", "", None, "critical", "LOW", ["low"]):
            with self.subTest(tier=tier):
                self.assertEqual(self.case(tier=tier).decide()["tier"], "high")

    def test_the_final_tier_is_the_ordinal_max(self):
        for votes, expected in ((("low", "medium"), "medium"), (("medium", "high"), "high"), (("low", "low"), "low"), (("low", "x"), "high")):
            with self.subTest(votes=votes):
                self.assertEqual(da.max_tier(*votes), expected)

    def test_a_scan_hit_alone_needs_a_human(self):
        result = self.case(scan=["x changes a lockfile"]).decide()
        self.assertEqual((result["action"], result["votes"]["scan"]), ("needs-human", "high"))


TAG_COMMIT = "d" * 40
DEV_COMMIT = "e" * 40
DEV_TIP = "f" * 40
MAIN_TIP = "9" * 40
BASE_COMMIT = "7" * 40
TAG_OBJECT = "6" * 40


def blob(n, mode="100644"):
    """A tree entry: [mode, sha]."""
    return [mode, str(n) * 40]


def backmerge_trees():
    """The five tree maps of a passing back-merge. Main changed a.py, the
    changelog, new.py (added) and gone.py (removed); dev changed only
    dev/only.py. The head takes main's side of every path main changed but the
    changelog, and keeps dev's own change. Dev's tip is still parent 1."""
    base = {
        "README.md": blob(1),
        "CHANGELOG.md": blob(2),
        "futureagi/a.py": blob(3),
        "futureagi/gone.py": blob(4),
        "dev/only.py": blob(5),
    }
    parent1 = {**base, "dev/only.py": blob(6)}
    parent2 = {**base, "futureagi/a.py": blob(7), "CHANGELOG.md": blob(8), "futureagi/new.py": blob(9)}
    del parent2["futureagi/gone.py"]
    head = {**parent1, "futureagi/a.py": blob(7), "futureagi/new.py": blob(9)}
    del head["futureagi/gone.py"]
    return {"base": base, "parent1": parent1, "parent2": parent2, "head": head, "dev": dict(parent1)}


def with_trees(**edits):
    """A passing back-merge whose trees are edited: name={path: entry or None}.
    An edit of parent 1 applies to dev's tip too, unless dev is edited itself,
    so dev stays where parent 1 is."""
    trees = backmerge_trees()
    if "parent1" in edits and "dev" not in edits:
        edits = {**edits, "dev": edits["parent1"]}
    for name, paths in edits.items():
        for path, value in paths.items():
            if value is None:
                trees[name].pop(path, None)
            else:
                trees[name][path] = value
    return backmerge_case(trees=trees)


def backmerge_case(**facts):
    """A release back-merge of v1.67.0 that passes every check. It has no
    reviewer and no verdict, so only the back-merge path can approve it."""
    case = Case()
    case.pr["user"] = {"login": da.RELEASE_BOT_LOGIN, "type": "Bot"}
    case.pr["head"]["ref"] = "chore/backmerge-main-v1670"
    case.pr["labels"] = []
    case.reviews, case.events, case.permissions = [], [], {}
    case.backmerge = {
        "parents": [DEV_COMMIT, TAG_COMMIT],
        "tags": [{"tag": "v1.67.0", "commit": TAG_COMMIT}],
        "parent1_on_dev": True,
        "tag_on_main": True,
        "train_json": {"v1.67.0": json.dumps({"release": "v1.67.0"})},
        "trees": backmerge_trees(),
        "trees_truncated": False,
    }
    case.backmerge.update(facts)
    return case


class BackmergeTests(unittest.TestCase):
    def check(self, case, action, reason=None, tight=False):
        result = case.decide(tight)
        self.assertEqual(result["action"], action, result)
        if reason:
            self.assertEqual(len(result["reasons"]), 1, result)
            self.assertIn(reason, result["reasons"][0], result)
        return result

    def test_a_checked_back_merge_approves_low_with_its_own_body(self):
        result = self.check(backmerge_case(), "approve")
        self.assertEqual((result["tier"], result["body"], result["head"]), ("low", da.BACKMERGE_APPROVAL_BODY, HEAD))
        self.assertEqual(result["reasons"], ["release back-merge checked mechanically against v1.67.0"])
        self.assertEqual(result["withdraw"], [])

    def test_the_back_merge_body_is_not_a_rule_body(self):
        self.assertNotIn(da.BACKMERGE_APPROVAL_BODY, da.RULE_BODIES)

    def test_a_back_merge_that_changes_nothing_on_main_approves(self):
        trees = backmerge_trees()
        trees["parent2"] = dict(trees["base"])
        trees["head"] = dict(trees["parent1"])
        self.check(backmerge_case(trees=trees), "approve")

    def test_the_accept_fixture_has_the_shapes_it_claims(self):
        trees = backmerge_trees()
        main_side = da.tree_diff(trees["base"], trees["parent2"])
        dev_side = da.tree_diff(trees["parent1"], trees["head"])
        self.assertEqual(main_side, {"CHANGELOG.md", "futureagi/a.py", "futureagi/new.py", "futureagi/gone.py"})
        self.assertEqual(dev_side, {"futureagi/a.py", "futureagi/new.py", "futureagi/gone.py"})

    def test_check_1_the_head_needs_exactly_two_parents(self):
        for parents in ([DEV_COMMIT], [DEV_COMMIT, TAG_COMMIT, OLD], []):
            with self.subTest(parents=parents):
                case = backmerge_case(parents=parents)
                result = case.decide()
                self.assertEqual(result["action"], "needs-human")
                self.assertTrue(any(f"parents: the head commit has {len(parents)} parents" in r for r in result["reasons"]), result)

    def test_check_2_no_release_bot_tag_for_the_branch_refuses(self):
        for tags in ([], [{"tag": "v1.68.0", "commit": TAG_COMMIT}]):
            with self.subTest(tags=tags):
                case = backmerge_case(tags=tags)
                self.check(case, "needs-human", "tag: 0 release-bot tags match 1670, not exactly 1")

    def test_check_2_two_tags_with_the_same_digits_refuse_and_are_named(self):
        tags = [{"tag": "v1.67.0", "commit": TAG_COMMIT}, {"tag": "v16.7.0", "commit": TAG_COMMIT}]
        result = self.check(backmerge_case(tags=tags), "needs-human", "tag: 2 release-bot tags match 1670, not exactly 1")
        self.assertIn("v1.67.0, v16.7.0", result["reasons"][0])

    def test_check_3_parent_2_must_be_the_tags_commit(self):
        case = backmerge_case(parents=[DEV_COMMIT, OLD])
        self.check(case, "needs-human", f"parent 2: {OLD} is not the commit of v1.67.0")

    def test_check_4_parent_1_must_be_on_dev(self):
        self.check(backmerge_case(parent1_on_dev=False), "needs-human", f"parent 1: {DEV_COMMIT} is not on dev")

    def test_check_5_train_json_must_name_the_release(self):
        for name, text, reason in [
            ("missing", None, "train.json: release/train.json is missing at v1.67.0"),
            ("not json", "{", "does not parse as JSON"),
            ("a list", "[]", "is not a JSON object"),
            ("a string", '"1.67.0"', "is not a JSON object"),
            ("no release", "{}", "release is None at v1.67.0, not 'v1.67.0'"),
            ("another release", json.dumps({"release": "v1.66.0"}), "release is 'v1.66.0' at v1.67.0, not 'v1.67.0'"),
            ("the bare form", json.dumps({"release": "1.67.0"}), "release is '1.67.0' at v1.67.0, not 'v1.67.0'"),
        ]:
            with self.subTest(name=name):
                self.check(backmerge_case(train_json={"v1.67.0": text}), "needs-human", reason)
        self.check(backmerge_case(train_json={}), "needs-human", "is missing at v1.67.0")

    def test_check_4b_the_tag_must_be_on_main(self):
        self.check(backmerge_case(tag_on_main=False), "needs-human", f"tag: v1.67.0 ({TAG_COMMIT}) is not on main")

    def test_check_3b_a_tag_that_is_not_a_commit_refuses(self):
        case = backmerge_case(tags=[{"tag": "v1.67.0", "commit": None}], tag_on_main=False)
        self.check(case, "needs-human", "tag: v1.67.0 does not point at a commit")

    def test_rule_2_the_changelog_keeps_dev_side(self):
        # The head takes main's changelog: main changed it, so rule 1 holds.
        self.check(with_trees(head={"CHANGELOG.md": blob(8)}), "needs-human", "CHANGELOG.md: changes between parent 1 and the head")

    def test_rule_1_names_every_extra_path_up_to_a_cap(self):
        edits = {f"dev/f{i:02}.py": blob(1) for i in range(12)}
        case = with_trees(parent1={}, head=edits)
        result = case.decide()
        self.assertEqual(result["action"], "needs-human", result)
        self.assertEqual(len(result["reasons"]), 1, result)
        self.assertIn("dev/f00.py", result["reasons"][0])
        self.assertIn("dev/f09.py", result["reasons"][0])
        self.assertNotIn("dev/f10.py", result["reasons"][0])
        self.assertTrue(result["reasons"][0].endswith("and 2 more"), result)

    def test_rule_3_a_main_path_added_or_removed_must_match_parent_2_too(self):
        self.check(with_trees(head={"futureagi/new.py": None}), "needs-human", "main's changes: the head differs from parent 2 at futureagi/new.py")
        self.check(
            with_trees(head={"futureagi/gone.py": blob(4)}),
            "needs-human",
            "main's changes: the head differs from parent 2 at futureagi/gone.py",
        )

    def test_rule_3_a_mode_change_on_main_must_be_taken(self):
        self.check(
            with_trees(parent2={"futureagi/a.py": blob(7, "100755")}),
            "needs-human",
            "main's changes: the head differs from parent 2 at futureagi/a.py",
        )

    def test_rule_4_a_changelog_changed_on_both_sides_refuses(self):
        # Dev changed it too and the head keeps dev's: T excludes it, rule 4 alone refuses.
        case = with_trees(parent1={"CHANGELOG.md": blob(11)}, head={"CHANGELOG.md": blob(11)})
        self.check(case, "needs-human", "both sides: changed on main and on dev, a person merges CHANGELOG.md")

    def test_regression_a_dev_only_file_reset_to_the_tags_blob(self):
        # dev/only.py is dev's (blob 6); the tag has the merge base's (blob 5).
        self.check(
            with_trees(head={"dev/only.py": blob(5)}),
            "needs-human",
            "paths: changed between parent 1 and the head but not on main: dev/only.py",
        )

    def test_regression_a_dev_only_file_deleted(self):
        self.check(
            with_trees(head={"dev/only.py": None}),
            "needs-human",
            "paths: changed between parent 1 and the head but not on main: dev/only.py",
        )

    def test_regression_a_dev_only_file_added_is_not_a_main_change(self):
        self.check(
            with_trees(head={"dev/extra.py": blob(1)}),
            "needs-human",
            "paths: changed between parent 1 and the head but not on main: dev/extra.py",
        )

    def test_regression_a_path_changed_on_both_sides_set_to_the_tags_blob(self):
        # Dev changed a.py (blob 10) as well as main (blob 7); the head takes main's.
        case = with_trees(parent1={"futureagi/a.py": blob(10)})
        self.check(case, "needs-human", "both sides: changed on main and on dev, a person merges futureagi/a.py")

    def test_regression_a_main_change_dropped(self):
        # The head keeps parent 1's a.py (the merge base's) instead of main's.
        self.check(
            with_trees(head={"futureagi/a.py": blob(3)}),
            "needs-human",
            "main's changes: the head differs from parent 2 at futureagi/a.py",
        )

    def test_regression_a_mode_only_change_on_a_path_main_did_not_touch(self):
        self.check(
            with_trees(head={"dev/only.py": blob(6, "100755")}),
            "needs-human",
            "paths: changed between parent 1 and the head but not on main: dev/only.py",
        )

    def test_regression_dev_changed_a_main_path_after_parent_1(self):
        # Dev's tip moved a.py (a path main changed) after the head was made.
        self.check(
            with_trees(dev={"futureagi/a.py": blob(10)}),
            "needs-human",
            "dev moved: changed on dev after parent 1, a person merges futureagi/a.py",
        )

    def test_regression_dev_removed_or_added_a_main_path_after_parent_1(self):
        self.check(with_trees(dev={"futureagi/new.py": blob(1)}), "needs-human", "dev moved: changed on dev after parent 1, a person merges futureagi/new.py")
        self.check(with_trees(dev={"futureagi/gone.py": None}), "needs-human", "dev moved: changed on dev after parent 1, a person merges futureagi/gone.py")

    def test_regression_dev_changed_the_changelog_after_parent_1(self):
        # The changelog is checked even on a back-merge where main did not touch it.
        trees = backmerge_trees()
        trees["parent2"]["CHANGELOG.md"] = trees["base"]["CHANGELOG.md"]
        trees["dev"]["CHANGELOG.md"] = blob(12)
        self.check(backmerge_case(trees=trees), "needs-human", "dev moved: changed on dev after parent 1, a person merges CHANGELOG.md")
        self.check(
            with_trees(dev={"CHANGELOG.md": blob(12)}),
            "needs-human",
            "dev moved: changed on dev after parent 1, a person merges CHANGELOG.md",
        )

    def test_a_dev_tip_that_moved_on_other_paths_still_approves(self):
        trees = backmerge_trees()
        trees["dev"].update({"dev/only.py": blob(13), "dev/later.py": blob(14), "README.md": blob(15)})
        self.check(backmerge_case(trees=trees), "approve")

    def test_regression_a_tag_commit_not_on_main(self):
        self.check(backmerge_case(tag_on_main=False), "needs-human", "is not on main")

    def test_regression_a_truncated_tree(self):
        self.check(backmerge_case(trees_truncated=True), "needs-human", "trees: a tree listing is truncated")

    def test_regression_a_missing_tree(self):
        for name in da.TREE_NAMES:
            with self.subTest(name=name):
                trees = backmerge_trees()
                trees[name] = None
                self.check(backmerge_case(trees=trees), "needs-human", f"trees: could not read the tree of {name}")

    def test_a_missing_trees_key_refuses_and_names_every_missing_fact(self):
        for key in ("parents", "tags", "parent1_on_dev", "tag_on_main", "train_json", "trees", "trees_truncated"):
            with self.subTest(key=key):
                case = backmerge_case()
                del case.backmerge[key]
                result = case.decide()
                self.assertEqual(result["action"], "needs-human", result)
                self.assertIn(f"facts: {key} was not read", result["reasons"])

    def test_a_tree_value_that_is_not_true_never_passes(self):
        for key in ("parent1_on_dev", "tag_on_main"):
            for value in (None, False, "ahead", 1):
                with self.subTest(key=key, value=value):
                    self.assertEqual(backmerge_case(**{key: value}).decide()["action"], "needs-human")

    def test_missing_facts_need_a_human(self):
        case = backmerge_case()
        case.backmerge = None
        result = self.check(case, "needs-human", "back-merge facts could not be read")
        self.assertEqual(result["tier"], "high")

    def test_a_scan_hit_needs_a_human_even_when_every_check_passes(self):
        case = backmerge_case()
        case.scan = [".github/workflows/x.yml needs a person"]
        result = self.check(case, "needs-human", "scan: .github/workflows/x.yml needs a person")
        self.assertEqual(result["tier"], "high")

    def test_a_scan_hit_adds_to_the_failed_checks(self):
        case = backmerge_case(parent1_on_dev=False)
        case.scan = ["x changes a lockfile"]
        result = case.decide()
        self.assertEqual(len(result["reasons"]), 2, result)
        self.assertEqual(result["reasons"][-1], "scan: x changes a lockfile")

    def test_tight_mode_makes_a_checked_back_merge_train(self):
        result = self.check(backmerge_case(), "train", tight=True)
        self.assertEqual(result["tier"], "medium")
        self.assertNotIn("body", result)
        self.assertTrue(any("APPROVAL_MODE_TIGHT" in r for r in result["reasons"]), result)

    def test_tight_mode_never_hides_a_failed_check(self):
        self.check(backmerge_case(parent1_on_dev=False), "needs-human", tight=True)

    def test_existing_checks_win_over_the_back_merge_path(self):
        for change, action, reason in [
            (lambda pr: pr.update(draft=True), "wait", "draft"),
            (lambda pr: pr["labels"].append({"name": "train:hold"}), "wait", "train:hold"),
            (lambda pr: pr["labels"].append({"name": "needs-human"}), "wait", "needs-human"),
            (lambda pr: pr["base"].update(ref="main"), "wait", "base is not dev"),
            (lambda pr: pr.update(state="closed"), "skip", "not open"),
            (lambda pr: pr["head"].update(repo={"full_name": "fork/repo"}), "skip", "from a fork"),
        ]:
            with self.subTest(reason=reason):
                case = backmerge_case()
                change(case.pr)
                result = case.decide()
                self.assertEqual(result["action"], action, result)
                self.assertEqual(len(result["reasons"]), 1, result)
                self.assertIn(reason, result["reasons"][0])

    def test_the_trigger_needs_the_release_bot_the_branch_the_repository_and_dev(self):
        self.assertTrue(da.is_backmerge(backmerge_case().pr))
        for name, change in [
            ("a person", lambda pr: pr.update(user={"login": "author", "type": "User"})),
            ("the bot login as a User", lambda pr: pr.update(user={"login": da.RELEASE_BOT_LOGIN, "type": "User"})),
            ("another bot", lambda pr: pr.update(user={"login": "other-app[bot]", "type": "Bot"})),
            ("another branch", lambda pr: pr["head"].update(ref="chore/backmerge-main-vx")),
            ("a longer branch", lambda pr: pr["head"].update(ref="chore/backmerge-main-v1670-x")),
            ("a prefixed branch", lambda pr: pr["head"].update(ref="x/chore/backmerge-main-v1670")),
            ("a non-ASCII digit", lambda pr: pr["head"].update(ref="chore/backmerge-main-v" + chr(0x661) + chr(0x662))),
            ("a fork", lambda pr: pr["head"].update(repo={"full_name": "fork/repo"})),
            ("no head repo", lambda pr: pr["head"].update(repo=None)),
            ("another base", lambda pr: pr["base"].update(ref="main")),
        ]:
            with self.subTest(name=name):
                case = backmerge_case()
                change(case.pr)
                self.assertFalse(da.is_backmerge(case.pr))

    def test_the_branch_name_with_a_non_bot_author_takes_the_review_path(self):
        for user in ({"login": "author", "type": "User"}, {"login": da.RELEASE_BOT_LOGIN, "type": "User"}):
            with self.subTest(user=user):
                case = backmerge_case()
                case.pr["user"] = user
                result = case.decide()
                self.assertEqual(result["action"], "wait", result)
                self.assertEqual(result["reasons"], [f"no reviewer requested by {APPROVER}"])

    def test_the_bot_with_another_branch_takes_the_review_path(self):
        case = backmerge_case()
        case.pr["head"]["ref"] = "chore/backmerge-main-vx"
        result = case.decide()
        self.assertEqual((result["action"], result["reasons"]), ("wait", [f"no reviewer requested by {APPROVER}"]))

    def test_the_helpers_read_tags_by_their_dotless_form(self):
        self.assertEqual(da.dotless("v1.67.0"), "1670")
        self.assertEqual(da.dotless("v16.7.0"), "1670")
        self.assertEqual(da.dotless("v1.6.70"), "1670")
        for tag in ("1.67.0", "v1.67", "v1.67.0-rc1", "v1.67.0\n", "v" + chr(0x661) + ".0.0", "", None):
            with self.subTest(tag=tag):
                self.assertIsNone(da.dotless(tag))

    def test_act_approves_with_the_result_body_when_it_has_one(self):
        for body, expected in [(da.BACKMERGE_APPROVAL_BODY, da.BACKMERGE_APPROVAL_BODY), (None, "a passing low-tier devflow agent review")]:
            with self.subTest(body=body):
                case, calls = backmerge_case(), []
                result = {"action": "approve", "reasons": [], "head": HEAD, "withdraw": [], "tier": "low"}
                if body:
                    result["body"] = body

                def fake(*args, stdin=None):
                    calls.append(args)
                    return json.dumps(case.pr)

                real_gh, da.gh = da.gh, fake
                da.print = lambda *a, **k: None
                try:
                    da.act(REPO, 1, case.pr, [], result, APPROVER)
                finally:
                    da.gh = real_gh
                    del da.print
                posted = [c[-1] for c in calls if "event=APPROVE" in c]
                self.assertEqual(len(posted), 1)
                self.assertIn(expected, posted[0])
                self.assertTrue(posted[0].startswith("body="))


API = f"repos/{REPO}"
BACKMERGE_PR = {"head": {"sha": HEAD, "ref": "chore/backmerge-main-v1670"}}


class FakeApi:
    """Maps request paths to canned answers. A path it does not know is a 404,
    and an Exception as an answer is raised."""

    def __init__(self, routes, releases):
        self.routes, self.releases, self.paths = routes, releases, []

    def gh(self, *args, stdin=None):
        path = args[-1] if args[1] == "-H" else args[1]
        self.paths.append(path)
        if path not in self.routes:
            raise subprocess.CalledProcessError(1, ["gh", *args], stderr="gh: Not Found (HTTP 404)")
        data = self.routes[path]
        if isinstance(data, Exception):
            raise data
        if "--jq" in args:
            for key in args[args.index("--jq") + 1].lstrip(".").split("."):
                data = data[key] if data is not None else None
            return f"{'null' if data is None else data}\n"  # what jq prints for null
        return data if isinstance(data, str) else json.dumps(data)

    def gh_list(self, path):
        self.paths.append(path)
        return self.releases


def tree_payload(tree, truncated=False):
    """What git/trees?recursive=1 answers for a tree map, plus a directory
    entry the facts layer must leave out."""
    kinds = {"160000": "commit", "040000": "tree"}
    entries = [{"path": "futureagi", "mode": "040000", "type": "tree", "sha": "0" * 40}]
    entries += [
        {"path": path, "mode": mode, "type": kinds.get(mode, "blob"), "sha": sha} for path, (mode, sha) in sorted(tree.items())
    ]
    return {"sha": "0" * 40, "truncated": truncated, "tree": entries}


def facts_routes(trees=None, **over):
    trees = trees or backmerge_trees()
    routes = {
        f"{API}/git/ref/heads/dev": {"object": {"type": "commit", "sha": DEV_TIP}},
        f"{API}/git/ref/heads/main": {"object": {"type": "commit", "sha": MAIN_TIP}},
        f"{API}/commits/{HEAD}": {"parents": [{"sha": DEV_COMMIT}, {"sha": TAG_COMMIT}]},
        f"{API}/git/ref/tags/v1.67.0": {"object": {"type": "commit", "sha": TAG_COMMIT}},
        f"{API}/compare/{DEV_COMMIT}...{DEV_TIP}": {"status": "ahead"},
        f"{API}/compare/{TAG_COMMIT}...{MAIN_TIP}": {"status": "identical"},
        f"{API}/compare/{DEV_COMMIT}...{TAG_COMMIT}": {"status": "diverged", "merge_base_commit": {"sha": BASE_COMMIT}},
        f"{API}/contents/release/train.json?ref={TAG_COMMIT}": json.dumps({"release": "v1.67.0"}),
    }
    shas = {"base": BASE_COMMIT, "parent1": DEV_COMMIT, "parent2": TAG_COMMIT, "head": HEAD, "dev": DEV_TIP}
    for name, sha in shas.items():
        routes[f"{API}/git/trees/{sha}?recursive=1"] = tree_payload(trees[name])
    routes.update(over)
    return routes


def release(tag, author=da.RELEASE_BOT_LOGIN, draft=False):
    return {"tag_name": tag, "draft": draft, "author": {"login": author}}


def read_facts(routes=None, releases=None):
    """(facts, the fake) of backmerge_facts() against canned API answers."""
    api = FakeApi(routes if routes is not None else facts_routes(), [release("v1.67.0")] if releases is None else releases)
    with mock.patch.object(da, "gh", api.gh), mock.patch.object(da, "gh_list", api.gh_list):
        return da.backmerge_facts(REPO, BACKMERGE_PR), api


class BackmergeFactsTests(unittest.TestCase):
    def test_the_facts_of_a_passing_back_merge_pass_every_check(self):
        trees = backmerge_trees()
        # A submodule and a symlink count as entries; a directory does not.
        trees["head"].update({"vendor/lib": ["160000", "8" * 40], "link": ["120000", "5" * 40]})
        for name in ("base", "parent1", "parent2", "dev"):
            trees[name].update({"vendor/lib": ["160000", "8" * 40], "link": ["120000", "5" * 40]})
        facts, api = read_facts(facts_routes(trees))
        self.assertEqual(
            facts,
            {
                "parents": [DEV_COMMIT, TAG_COMMIT],
                "tags": [{"tag": "v1.67.0", "commit": TAG_COMMIT}],
                "parent1_on_dev": True,
                "tag_on_main": True,
                "train_json": {"v1.67.0": json.dumps({"release": "v1.67.0"})},
                "trees": trees,
                "trees_truncated": False,
            },
        )
        self.assertEqual(da.backmerge_problems(BACKMERGE_PR, facts), [])

    def test_only_the_release_bots_tags_are_resolved(self):
        releases = [
            release("v1.67.0"),
            release("v16.7.0", author="someone"),
            release("v1.68.0"),
            release("v" + chr(0x661) + chr(0x662) + ".7.0"),
        ]
        facts, api = read_facts(releases=releases)
        self.assertEqual(facts["tags"], [{"tag": "v1.67.0", "commit": TAG_COMMIT}])
        self.assertFalse(any("v16.7.0" in p for p in api.paths), api.paths)

    def test_a_draft_release_is_skipped(self):
        facts, api = read_facts(releases=[release("v1.67.0"), release("v1.6.70", draft=True)])
        self.assertEqual([t["tag"] for t in facts["tags"]], ["v1.67.0"])
        self.assertFalse(any("v1.6.70" in p for p in api.paths), api.paths)

    def test_two_release_bot_tags_for_the_branch_are_both_listed(self):
        routes = facts_routes(**{f"{API}/git/ref/tags/v16.7.0": {"object": {"type": "commit", "sha": OLD}}})
        facts, _ = read_facts(routes, [release("v1.67.0"), release("v16.7.0")])
        self.assertEqual([t["tag"] for t in facts["tags"]], ["v1.67.0", "v16.7.0"])
        self.assertFalse(facts["tag_on_main"])

    def test_a_parent_that_is_not_on_dev_reads_false(self):
        for status in ("diverged", "behind"):
            with self.subTest(status=status):
                facts, _ = read_facts(facts_routes(**{f"{API}/compare/{DEV_COMMIT}...{DEV_TIP}": {"status": status}}))
                self.assertIs(facts["parent1_on_dev"], False)
                self.assertIs(facts["tag_on_main"], True)

    def test_a_tag_that_is_not_on_main_reads_false(self):
        for status in ("diverged", "behind"):
            with self.subTest(status=status):
                facts, _ = read_facts(facts_routes(**{f"{API}/compare/{TAG_COMMIT}...{MAIN_TIP}": {"status": status}}))
                self.assertIs(facts["tag_on_main"], False)
                self.assertIs(facts["parent1_on_dev"], True)

    def test_a_truncated_tree_is_flagged_and_unreadable(self):
        trees = backmerge_trees()
        facts, _ = read_facts(facts_routes(**{f"{API}/git/trees/{TAG_COMMIT}?recursive=1": tree_payload(trees["parent2"], True)}))
        self.assertIs(facts["trees_truncated"], True)
        self.assertIsNone(facts["trees"]["parent2"])
        self.assertIsInstance(facts["trees"]["head"], dict)
        self.assertTrue(any(p.startswith("trees: a tree listing is truncated") for p in da.backmerge_problems(BACKMERGE_PR, facts)))

    def test_a_tree_answer_without_the_truncated_flag_is_not_trusted(self):
        payload = tree_payload(backmerge_trees()["head"])
        del payload["truncated"]
        facts, _ = read_facts(facts_routes(**{f"{API}/git/trees/{HEAD}?recursive=1": payload}))
        self.assertIs(facts["trees_truncated"], True)
        self.assertIsNone(facts["trees"]["head"])

    def test_an_unreadable_tree_reads_none_and_other_errors_raise(self):
        routes = facts_routes()
        del routes[f"{API}/git/trees/{HEAD}?recursive=1"]
        facts, _ = read_facts(routes)
        self.assertIsNone(facts["trees"]["head"])
        self.assertIs(facts["trees_truncated"], False)
        self.assertTrue(any("could not read the tree of head" in p for p in da.backmerge_problems(BACKMERGE_PR, facts)))
        broken = facts_routes(**{f"{API}/git/trees/{HEAD}?recursive=1": subprocess.CalledProcessError(1, ["gh"], stderr="HTTP 500")})
        with self.assertRaises(subprocess.CalledProcessError):
            read_facts(broken)

    def test_an_annotated_tag_is_peeled_to_its_commit(self):
        routes = facts_routes(
            **{
                f"{API}/git/ref/tags/v1.67.0": {"object": {"type": "tag", "sha": TAG_OBJECT}},
                f"{API}/git/tags/{TAG_OBJECT}": {"object": {"type": "commit", "sha": TAG_COMMIT}},
            }
        )
        facts, api = read_facts(routes)
        self.assertEqual(facts["tags"], [{"tag": "v1.67.0", "commit": TAG_COMMIT}])
        self.assertIn(f"{API}/git/tags/{TAG_OBJECT}", api.paths)
        self.assertIs(facts["tag_on_main"], True)

    def test_a_tag_that_does_not_end_at_a_commit_reads_none(self):
        for name, routes in [
            ("a tree", {f"{API}/git/ref/tags/v1.67.0": {"object": {"type": "tree", "sha": TAG_OBJECT}}}),
            (
                "an annotated blob",
                {
                    f"{API}/git/ref/tags/v1.67.0": {"object": {"type": "tag", "sha": TAG_OBJECT}},
                    f"{API}/git/tags/{TAG_OBJECT}": {"object": {"type": "blob", "sha": TAG_COMMIT}},
                },
            ),
        ]:
            with self.subTest(name=name):
                facts, api = read_facts(facts_routes(**routes))
                self.assertEqual(facts["tags"], [{"tag": "v1.67.0", "commit": None}])
                self.assertIs(facts["tag_on_main"], False)
                self.assertEqual(facts["train_json"], {})
                self.assertFalse(any("train.json" in p or "None" in p for p in api.paths), api.paths)
                self.assertIn("tag: v1.67.0 does not point at a commit", da.backmerge_problems(BACKMERGE_PR, facts))

    def test_branches_are_resolved_to_shas_before_any_compare(self):
        facts, api = read_facts()
        self.assertFalse(any("...dev" in p or "...main" in p for p in api.paths), api.paths)
        self.assertIn(f"{API}/compare/{DEV_COMMIT}...{DEV_TIP}", api.paths)
        self.assertIn(f"{API}/compare/{TAG_COMMIT}...{MAIN_TIP}", api.paths)
        self.assertIn(f"{API}/compare/{DEV_COMMIT}...{TAG_COMMIT}", api.paths)

    def test_devs_tree_is_read_at_the_resolved_dev_sha(self):
        facts, api = read_facts()
        self.assertIn(f"{API}/git/trees/{DEV_TIP}?recursive=1", api.paths)
        self.assertEqual(facts["trees"]["dev"], backmerge_trees()["dev"])
        self.assertNotIn(f"{API}/git/trees/dev?recursive=1", api.paths)

    def test_a_truncated_dev_tree_is_unreadable_and_refuses(self):
        payload = tree_payload(backmerge_trees()["dev"], True)
        facts, _ = read_facts(facts_routes(**{f"{API}/git/trees/{DEV_TIP}?recursive=1": payload}))
        self.assertIsNone(facts["trees"]["dev"])
        problems = da.backmerge_problems(BACKMERGE_PR, facts)
        self.assertTrue(any("could not read the tree of dev" in p for p in problems), problems)

    def test_a_dev_tip_that_is_not_a_sha_reads_unread(self):
        routes = facts_routes(**{f"{API}/git/ref/heads/dev": {"object": {"type": "commit", "sha": "dev"}}})
        facts, api = read_facts(routes)
        self.assertIsNone(facts["trees"]["dev"])
        self.assertIs(facts["parent1_on_dev"], False)
        self.assertFalse(any(p.endswith("...dev") or "/git/trees/dev" in p for p in api.paths), api.paths)
        result = backmerge_case(**facts).decide()
        self.assertEqual(result["action"], "needs-human", result)
        self.assertIn("parent 1: " + DEV_COMMIT + " is not on dev", result["reasons"])

    def test_a_main_tip_that_is_not_a_sha_reads_false(self):
        routes = facts_routes(**{f"{API}/git/ref/heads/main": {"object": {"type": "commit", "sha": "main"}}})
        facts, api = read_facts(routes)
        self.assertIs(facts["tag_on_main"], False)
        self.assertFalse(any(p.endswith("...main") for p in api.paths), api.paths)

    def test_a_merge_base_that_is_not_a_sha_leaves_the_base_tree_unread(self):
        for name, answer in [
            ("null", {"status": "diverged", "merge_base_commit": None}),
            ("a branch name", {"status": "diverged", "merge_base_commit": {"sha": "main"}}),
            ("a short sha", {"status": "diverged", "merge_base_commit": {"sha": BASE_COMMIT[:7]}}),
            ("upper case", {"status": "diverged", "merge_base_commit": {"sha": "A" * 40}}),
        ]:
            with self.subTest(name=name):
                facts, api = read_facts(facts_routes(**{f"{API}/compare/{DEV_COMMIT}...{TAG_COMMIT}": answer}))
                self.assertIsNone(facts["trees"]["base"])
                # Exactly parent 1, parent 2, the head and dev's tip are requested,
                # each once by its full sha, and nothing by the merge base's value.
                self.assertEqual(
                    sorted(p for p in api.paths if "/git/trees/" in p),
                    sorted(f"{API}/git/trees/{sha}?recursive=1" for sha in (DEV_COMMIT, TAG_COMMIT, HEAD, DEV_TIP)),
                    api.paths,
                )
                case = backmerge_case(**facts)
                result = case.decide()
                self.assertEqual(result["action"], "needs-human", result)
                self.assertIn("trees: could not read the tree of base", result["reasons"])

    def test_a_branch_that_does_not_point_at_a_commit_raises(self):
        routes = facts_routes(**{f"{API}/git/ref/heads/main": {"object": {"type": "tag", "sha": TAG_OBJECT}}})
        with self.assertRaises(ValueError):
            read_facts(routes)

    def test_a_head_without_two_parents_reads_no_parent_trees(self):
        routes = facts_routes(**{f"{API}/commits/{HEAD}": {"parents": [{"sha": DEV_COMMIT}]}})
        facts, api = read_facts(routes)
        self.assertEqual(facts["parents"], [DEV_COMMIT])
        self.assertEqual([n for n, t in facts["trees"].items() if t is None], ["base", "parent1", "parent2"])
        self.assertFalse(any(f"{DEV_COMMIT}...{TAG_COMMIT}" in p for p in api.paths), api.paths)
        self.assertTrue(any("parents: the head commit has 1 parents" in p for p in da.backmerge_problems(BACKMERGE_PR, facts)))

    def test_read_tree_requests_nothing_but_a_full_lowercase_hex_sha(self):
        for value in (None, "", "dev", "main", "v1.67.0", "a" * 7, "a" * 39, "a" * 41, "A" * 40, "g" * 40, "a" * 39 + "\n", "HEAD~1", 12, ["a" * 40]):
            with self.subTest(value=value):
                calls = []

                def fake(*args, stdin=None):
                    calls.append(args)
                    return json.dumps(tree_payload({}))

                with mock.patch.object(da, "gh", fake):
                    self.assertEqual(da.read_tree(REPO, value), (None, False))
                self.assertEqual(calls, [])

    def test_read_tree_still_reads_a_full_sha(self):
        with mock.patch.object(da, "gh", lambda *args, stdin=None: json.dumps(tree_payload({"a": blob(1)}))):
            self.assertEqual(da.read_tree(REPO, "a" * 40), ({"a": blob(1)}, False))

    def test_the_only_file_read_is_train_json_at_the_tags_commit(self):
        _, api = read_facts()
        self.assertEqual([p for p in api.paths if "/contents/" in p], [f"{API}/contents/release/train.json?ref={TAG_COMMIT}"])


def scan(*files, base=None, head=None):
    texts = {"base": base or {}, "head": head or {}}
    return da.risk_scan(list(files), lambda path, side: texts[side].get(path))


def patch(*lines):
    return "@@ -1,0 +1,9 @@\n" + "\n".join(lines)


MIGRATION = "futureagi/tracer/migrations/0121_x.py"
TDB = "futureagi/tracer/services/trajectdb/schema/039_x.sql"


class FloorTests(unittest.TestCase):
    """Item 2: approval, assignment, CI and queue policy always need a person."""

    def test_2_policy_files_alone_need_a_human(self):
        for path in (
            ".github/scripts/devflow_train.py",
            ".github/scripts/ci_scope.py",
            ".github/scripts/reviewer-rotation.mjs",
            ".github/merge-queue/dev.ruleset.json",
            ".github/workflows/admin-pr-approval.yml",
            ".github/CODEOWNERS",
            "docs/CODEOWNERS",
            "scripts/check_update_safety.py",
            "futureagi/.ci/test_db_dump.py",
            "e2e/scripts/shard.mjs",
            "e2e/playwright.config.ts",
            "futureagi/pytest.ini",
            "futureagi/pyproject.toml",
            "deploy/update/raw-sql-sources.json",
            ".agents/skills/reviewing-prs/SKILL.md",
            ".claude/settings.json",
        ):
            with self.subTest(path=path):
                hits = scan({"filename": path, "status": "modified", "patch": "+x"})
                self.assertEqual(len(hits), 1)
                case = Case()
                case.scan = hits
                self.assertEqual(case.decide()["action"], "needs-human")

    def test_ordinary_paths_are_not_on_the_floor(self):
        for path in ("futureagi/tracer/views/span.py", "x/.github/a.yml", "e2e/flows/a.spec.ts", "docs/scripts/a.md"):
            with self.subTest(path=path):
                self.assertFalse(da.floor_path(path))


class RiskScanTests(unittest.TestCase):
    def test_destructive_django_operations_hit(self):
        for op in ("RemoveField", "DeleteModel", "RenameField", "RenameModel", "RunSQL", "RunPython"):
            with self.subTest(op=op):
                hits = scan({"filename": MIGRATION, "status": "added", "patch": patch(f"+        migrations.{op}(")})
                self.assertEqual(hits, [f"{MIGRATION} adds {op}"])

    def test_an_additive_migration_is_low(self):
        self.assertEqual(scan({"filename": MIGRATION, "status": "added", "patch": patch("+ migrations.AddField(")}), [])

    def test_a_changed_migration_is_scanned_whole(self):
        hits = scan({"filename": MIGRATION, "status": "modified", "patch": "+x"}, head={MIGRATION: "migrations.RunPython(f)"})
        self.assertEqual(hits, [f"{MIGRATION} adds RunPython"])

    def test_trajectdb_destructive_statements_hit_and_comments_do_not(self):
        for line, found in (
            ("+DROP TABLE x;", "DROP"),
            ("+PURGE TRACE 'a';", "PURGE"),
            ("+ALTER TABLE x DELETE WHERE id = 'a';", "ALTER TABLE ... DELETE"),
        ):
            with self.subTest(line=line):
                hits = scan({"filename": TDB, "status": "added", "patch": patch(line)})
                self.assertEqual(hits, [f"{TDB} adds {found}"])
        self.assertEqual(scan({"filename": TDB, "status": "added", "patch": patch("+-- DROP old", "+ALTER TABLE x ADD COLUMN y")}), [])

    def test_the_schema_pack_itself_is_in_scope_of_the_scan(self):
        # A moved or renamed schema folder would switch the rule off silently.
        schema = Path(da.__file__).resolve().parents[2] / "futureagi/tracer/services/trajectdb/schema"
        files = sorted(schema.glob("*.sql"))
        self.assertGreater(len(files), 5)
        for path in files:
            self.assertTrue(da.is_migration(f"futureagi/tracer/services/trajectdb/schema/{path.name}"))

    def test_manifest_dependency_changes_hit(self):
        path = "frontend/package.json"
        item = {"filename": path, "status": "modified"}
        self.assertEqual(
            scan(item, base={path: '{"dependencies": {"a": "1"}}'}, head={path: '{"dependencies": {"a": "2"}}'}),
            [f"{path} changes dependencies"],
        )
        self.assertEqual(scan(item, base={path: '{"scripts": {}}'}, head={path: '{"scripts": {"x": "y"}}'}), [])

    def test_a_lockfile_or_requirements_change_is_a_hit_in_any_directory(self):
        for path in ("uv.lock", "frontend/yarn.lock", "x/requirements-dev.txt", "agentcc-gateway/go.sum"):
            with self.subTest(path=path):
                self.assertEqual(scan({"filename": path, "status": "modified"}), [f"{path} changes a lockfile"])

    def test_an_unread_listing_is_a_hit(self):
        files = [{"filename": f"docs/{i}.md", "status": "added"} for i in range(da.FILES_CAP)]
        self.assertEqual(scan(*files), [f"{da.FILES_CAP} files, the most the listing returns"])


class RenameTests(unittest.TestCase):
    """Item 4e: every rule reads both names of a rename."""

    def test_4e_a_workflow_renamed_out_of_github_is_a_floor_hit(self):
        hits = scan({"filename": "docs/ci.yml", "previous_filename": ".github/workflows/ci.yml", "status": "renamed"})
        self.assertEqual(len(hits), 1)
        self.assertIn(".github/workflows/ci.yml", hits[0])

    def test_4e_a_migration_moved_out_of_migrations_is_a_hit(self):
        hits = scan({"filename": "futureagi/tracer/old_0121_x.py", "previous_filename": MIGRATION, "status": "renamed"})
        self.assertEqual(hits, [f"futureagi/tracer/old_0121_x.py is renamed from {MIGRATION}"])

    def test_4e_a_lockfile_renamed_away_is_a_hit(self):
        self.assertEqual(
            scan({"filename": "frontend/yarn.lock.bak", "previous_filename": "frontend/yarn.lock", "status": "renamed"}),
            ["frontend/yarn.lock.bak changes a lockfile"],
        )

    def test_4e_a_manifest_renamed_away_is_a_hit_and_a_moved_one_reads_the_old_path(self):
        hits = scan({"filename": "frontend/package.json.old", "previous_filename": "frontend/package.json", "status": "renamed"})
        self.assertEqual(hits, ["frontend/package.json.old is renamed from frontend/package.json"])
        moved = {"filename": "web/package.json", "previous_filename": "frontend/package.json", "status": "renamed"}
        same = '{"dependencies": {"a": "1"}}'
        self.assertEqual(scan(moved, base={"frontend/package.json": same}, head={"web/package.json": same}), [])


class ScanPrMergeBaseTests(unittest.TestCase):
    """scan_pr reads the base side of a changed manifest at the merge base,
    and only a full commit sha names that merge base."""

    PR = {"head": {"sha": "b" * 40}, "base": {"sha": "c" * 40}}
    FILES = [{"filename": "web/package.json", "status": "modified"}]
    SAME = '{"dependencies": {"a": "1"}}'

    def scan(self, merge_base):
        reads = []

        def read_file(repo, path, ref):
            reads.append(ref)
            return self.SAME

        with mock.patch.object(da, "gh_list", return_value=self.FILES), \
                mock.patch.object(da, "gh", return_value=merge_base + "\n"), \
                mock.patch.object(da, "read_file", side_effect=read_file):
            return da.scan_pr("future-agi/future-agi", 1, self.PR), reads

    def test_a_merge_base_that_is_not_a_sha_is_a_hit_and_is_never_read(self):
        for value in ("null", "", "dev", "a" * 39, "A" * 40):
            with self.subTest(merge_base=value):
                hits, reads = self.scan(value)
                self.assertIn("the merge base could not be read, so the scan could not compare against it", hits)
                self.assertIn("web/package.json could not be read", hits)
                self.assertNotIn(value, reads)
                self.assertEqual(reads, ["b" * 40])  # the head side only

    def test_a_full_sha_merge_base_is_read_and_an_unchanged_manifest_is_clean(self):
        hits, reads = self.scan("d" * 40)
        self.assertEqual(hits, [])
        self.assertEqual(sorted(reads), sorted(["b" * 40, "d" * 40]))


class MainTests(unittest.TestCase):
    def test_help_survives_a_missing_docstring(self):
        # python -OO strips docstrings, so __doc__ is None.
        saved, da.__doc__ = da.__doc__, None
        try:
            with self.assertRaises(SystemExit) as raised:
                da.main(["--help"])
        finally:
            da.__doc__ = saved
        self.assertEqual(raised.exception.code, 0)

    def test_devflow_mode_approves_then_admits_to_the_train(self):
        code, calls, decisions = run_main(Case())
        posted = writes(calls)
        self.assertEqual((code, decisions[0]["action"]), (0, "approve"))
        self.assertIn("event=APPROVE", posted[0])
        self.assertEqual(posted[1][-1], "labels[]=devflow:train")
        self.assertEqual(len(posted), 2)

    def test_an_approved_and_labelled_head_writes_nothing(self):
        case = Case()
        case.reviews.append(review(APPROVER, state="APPROVED", body="Approved automatically."))
        case.pr["labels"].append({"name": "devflow:train"})
        self.assertEqual(writes(run_main(case)[1]), [])

    def test_4c_a_later_block_on_the_same_head_withdraws_the_approval(self):
        case = Case()
        bot = review(APPROVER, state="APPROVED", body="Approved automatically.")
        case.reviews = [review(at="2026-11-26T10:00:00Z"), bot, review(at="2026-11-26T11:00:00Z", verdict="block")]
        case.pr["labels"].append({"name": "devflow:train"})
        code, calls, decisions = run_main(case)
        self.assertEqual((code, decisions[0]["action"]), (0, "wait"))
        posted = writes(calls)
        self.assertEqual(posted[0][3], f"repos/{REPO}/pulls/1/reviews/{bot['id']}/dismissals")
        self.assertEqual(posted[1][2:4], ("DELETE", f"repos/{REPO}/issues/1/labels/devflow%3Atrain"))
        self.assertEqual(len(posted), 2)

    def test_4c_high_withdraws_and_asks_for_a_person(self):
        case = Case()
        bot = review(APPROVER, state="APPROVED", body="Approved automatically.")
        case.reviews = [review(tier="high"), bot]
        posted = writes(run_main(case)[1])
        self.assertIn("dismissals", posted[0][3])
        self.assertEqual(posted[1][-1], "labels[]=needs-human")

    def test_4c_medium_keeps_its_train_label_and_loses_a_bot_approval(self):
        case = Case()
        bot = review(APPROVER, state="APPROVED", body="Approved automatically.")
        case.reviews = [review(tier="medium"), bot]
        case.pr["labels"].append({"name": "devflow:train"})
        posted = writes(run_main(case)[1])
        self.assertEqual(len(posted), 1)
        self.assertIn("dismissals", posted[0][3])

    def test_a_wait_keeps_the_admin_rules_approval_on_an_admins_pull_request(self):
        # The first switch to devflow mode withdrew every queued admin
        # approval this way: no reviewer requested, so wait.
        case = Case()
        case.events = []
        case.reviews = [review(APPROVER, state="APPROVED", body=da.ADMIN_APPROVAL_BODY)]
        code, calls, decisions = run_main(case, author_permission="admin")
        self.assertEqual((code, decisions[0]["action"], decisions[0]["withdraw"]), (0, "wait", []))
        self.assertEqual(writes(calls), [])

    def test_needs_human_keeps_the_admin_rules_approval_and_adds_the_label(self):
        case = Case()
        case.reviews = [review(tier="high"), review(APPROVER, state="APPROVED", body=da.ADMIN_APPROVAL_BODY)]
        posted = writes(run_main(case, author_permission="admin")[1])
        self.assertEqual([p[-1] for p in posted], ["labels[]=needs-human"])

    def test_every_other_bot_approval_is_still_withdrawn(self):
        own = "Approved automatically: a passing low-tier devflow agent review on this commit."
        for name, body, author_permission, editors in [
            ("devflow's own approval on an admin's pull request", own, "admin", []),
            ("the admin body on a non-admin's pull request", da.ADMIN_APPROVAL_BODY, "write", []),
            ("the admin body edited by another login", da.ADMIN_APPROVAL_BODY, "admin", ["someone"]),
        ]:
            with self.subTest(name=name):
                case = Case()
                case.events = []
                bot = review(APPROVER, state="APPROVED", body=body)
                case.reviews = [bot]
                case.edits = {bot["id"]: editors}
                posted = writes(run_main(case, author_permission=author_permission)[1])
                self.assertEqual([p[3] for p in posted], [f"repos/{REPO}/pulls/1/reviews/{bot['id']}/dismissals"])

    def kept(self, body, author_permission, trusted, editors=(), base="dev"):
        """The ids a wait withdraws when the approver's only review has `body`."""
        case = Case()
        case.events = []
        case.pr["base"]["ref"] = base
        bot = review(APPROVER, state="APPROVED", body=body)
        case.reviews = [bot]
        case.edits = {bot["id"]: list(editors)}
        code, calls, decisions = run_main(case, author_permission=author_permission, trusted=trusted)
        self.assertEqual((code, decisions[0]["action"]), (0, "wait"))
        withdrawn = [p[3] for p in writes(calls)]
        self.assertEqual(withdrawn, [f"repos/{REPO}/pulls/1/reviews/{i}/dismissals" for i in decisions[0]["withdraw"]])
        return decisions[0]["withdraw"] == []

    def test_a_wait_keeps_the_trusted_rules_approval_on_a_listed_authors_pull_request(self):
        for trusted in ("author", " AUTHOR ", "someone,\tAuthor"):
            with self.subTest(trusted=trusted):
                self.assertTrue(self.kept(da.TRUSTED_APPROVAL_BODY, "write", trusted))

    def test_an_admin_moved_to_the_list_keeps_the_approval_already_there(self):
        # Narrowing admin must not withdraw the admin rule's queued approvals.
        self.assertTrue(self.kept(da.ADMIN_APPROVAL_BODY, "write", "author"))
        self.assertTrue(self.kept(da.TRUSTED_APPROVAL_BODY, "admin", None))

    def test_the_trusted_rules_approval_is_withdrawn_unless_the_author_qualifies(self):
        own = "Approved automatically: a passing low-tier devflow agent review on this commit."
        for name, body, permission, trusted, editors, base in [
            ("unset list", da.TRUSTED_APPROVAL_BODY, "write", None, [], "dev"),
            ("empty list", da.TRUSTED_APPROVAL_BODY, "write", " , ", [], "dev"),
            ("another login listed", da.TRUSTED_APPROVAL_BODY, "write", "someone,authors", [], "dev"),
            ("listed without write", da.TRUSTED_APPROVAL_BODY, "read", "author", [], "dev"),
            ("edited by another login", da.TRUSTED_APPROVAL_BODY, "write", "author", ["someone"], "dev"),
            ("forged body", da.TRUSTED_APPROVAL_BODY + " ", "write", "author", [], "dev"),
            ("devflow's own approval", own, "write", "author", [], "dev"),
            ("retargeted to main", da.TRUSTED_APPROVAL_BODY, "write", "author", [], "main"),
            ("admin body, retargeted to main", da.ADMIN_APPROVAL_BODY, "write", "author", [], "main"),
        ]:
            with self.subTest(name=name):
                self.assertFalse(self.kept(body, permission, trusted, editors, base))

    def test_the_trusted_login_list_parses_like_the_workflow(self):
        self.assertEqual(da.trusted_logins(None), frozenset())
        self.assertEqual(da.trusted_logins(" ,, "), frozenset())
        self.assertEqual(da.trusted_logins(" Ann ,bob\n\tCAROL dave"), {"ann", "bob", "carol", "dave"})

    def test_4d_a_draft_or_needs_human_at_write_time_gets_no_approval(self):
        for name, change in [
            ("draft", lambda pr: pr.update(draft=True)),
            ("needs-human", lambda pr: pr["labels"].append({"name": "needs-human"})),
            ("train:hold", lambda pr: pr["labels"].append({"name": "train:hold"})),
            ("retarget", lambda pr: pr["base"].update(ref="main")),
            ("new head", lambda pr: pr["head"].update(sha=OLD)),
        ]:
            with self.subTest(name=name):
                case = Case()
                case.live_pr = copy.deepcopy(case.pr)
                change(case.live_pr)
                code, calls, decisions = run_main(case)
                self.assertEqual((code, decisions[0]["action"]), (0, "approve"))
                self.assertEqual(writes(calls), [])

    def test_observe_writes_nothing(self):
        case = Case()
        case.reviews = [review(verdict="block"), review(APPROVER, state="APPROVED", body="x")]
        for case, action in ((Case(), "approve"), (case, "wait")):
            code, calls, decisions = run_main(case, mode="observe")
            self.assertEqual((code, decisions[0]["action"], writes(calls)), (0, action, []))

    def test_main_scans_against_the_merge_base(self):
        case = Case()
        case.files = [{"filename": "frontend/package.json", "status": "modified", "patch": "+"}]
        case.texts = {
            ("frontend/package.json", MERGE_BASE): '{"dependencies": {"a": "1"}}',
            ("frontend/package.json", HEAD): '{"dependencies": {"a": "2"}}',
        }
        code, calls, decisions = run_main(case, mode="observe")
        self.assertEqual(decisions[0]["action"], "needs-human")
        self.assertIn(f"repos/{REPO}/compare/{OLD}...{HEAD}", [c[1] for c in calls])

    def test_the_sweep_decides_each_candidate(self):
        code, calls, decisions = run_main(Case(), extra=["--sweep"])
        self.assertEqual((code, [d["pr"] for d in decisions]), (0, [1]))
        case = Case()
        case.pr["labels"] = []
        self.assertEqual(run_main(case, extra=["--sweep"])[2], [])

    def test_any_exception_on_one_pull_request_fails_the_run(self):
        for error in (RuntimeError("boom"), KeyError("object"), ValueError("bad")):
            with self.subTest(error=type(error).__name__):
                with mock.patch.object(da, "process", side_effect=error):
                    self.assertEqual(run_main(Case())[0], 2)

    def test_a_failed_pull_request_does_not_stop_the_next_one(self):
        seen = []

        def process(repo, number, *rest):
            seen.append(number)
            raise RuntimeError("boom")

        with mock.patch.object(da, "sweep_numbers", return_value=[1, 2]), mock.patch.object(da, "process", process):
            self.assertEqual(run_main(Case(), extra=["--sweep"])[0], 2)
        self.assertEqual(seen, [1, 2])

    def test_a_missing_approver_login_decides_nothing(self):
        saved = da.os.environ.pop("DEVFLOW_APPROVER_BOT", None)
        try:
            for value in (None, "", "[bot]", "devflow-approver"):
                with self.subTest(value=value):
                    if value is not None:
                        da.os.environ["DEVFLOW_APPROVER_BOT"] = value
                    self.assertEqual(da.main(["--repo", REPO, "--pr", "1"]), 2)
        finally:
            da.os.environ.pop("DEVFLOW_APPROVER_BOT", None)
            if saved is not None:
                da.os.environ["DEVFLOW_APPROVER_BOT"] = saved


def job(path: Path, name: str) -> str:
    body = path.read_text().split(f"\n  {name}:\n", 1)[1]
    return re.split(r"\n  [a-z][a-z-]*:\n", body, maxsplit=1)[0]


class WorkflowTests(unittest.TestCase):
    def test_1_approval_never_runs_pull_request_code(self):
        # The bundle's merge-ref approval workflow must not come back.
        self.assertFalse((WORKFLOWS / "devflow-approval.yml").exists())
        approval, sweep = APPROVAL.read_text(), SWEEP.read_text()
        self.assertRegex(approval, r"(?m)^on:\n  pull_request_target:\n")
        self.assertNotRegex(approval, r"(?m)^  pull_request:")
        self.assertRegex(sweep, r"(?m)^on:\n  schedule:\n")
        for text in (approval, sweep):
            self.assertNotIn("github.event.pull_request.head.sha }}\n          persist", text)
            for ref in re.findall(r"ref: (.+)", text):
                self.assertEqual(ref.strip(), "${{ github.workflow_sha }}")

    def test_1_only_base_controlled_files_read_the_approver_key(self):
        for path in sorted(WORKFLOWS.glob("*.y*ml")):
            if "DEVFLOW_APPROVER_PRIVATE_KEY" in path.read_text():
                with self.subTest(path=path.name):
                    self.assertIn(
                        path.name,
                        {"admin-pr-approval.yml", "devflow-approval-sweep.yml", "reviewer-assigner.yml", "devflow-train.yml"},
                    )
        # The batch train reads it only in its approve job: a dispatch on dev.
        train = (WORKFLOWS / "devflow-train.yml").read_text()
        before, approve = train.split("\n  approve:\n", 1)
        self.assertNotIn("DEVFLOW_APPROVER_PRIVATE_KEY", before)
        self.assertIn("github.ref == 'refs/heads/dev'", approve.split("runs-on:", 1)[0])

    def test_3a_the_default_mode_approves_admins_only(self):
        admin, devflow = job(APPROVAL, "admin"), job(APPROVAL, "devflow")
        # The admin rule runs in every mode; the devflow job decides dev only.
        self.assertNotIn("APPROVAL_MODE", admin)
        self.assertIn("github.event.pull_request.base.ref == 'dev' &&", devflow)
        self.assertIn(
            "contains(fromJSON('[\"opened\", \"synchronize\"]'), github.event.action)",
            admin.split("runs-on:", 1)[0],
        )
        self.assertIn("(vars.APPROVAL_MODE == 'devflow' || vars.APPROVAL_MODE == 'observe')", devflow)
        self.assertIn("vars.APPROVAL_MODE == 'devflow' || vars.APPROVAL_MODE == 'observe'", job(SWEEP, "sweep"))

    def test_the_admin_rules_bodies_are_the_ones_devflow_keeps(self):
        approve = job(APPROVAL, "approve")
        self.assertIn(f'admin) body="{da.ADMIN_APPROVAL_BODY}" ;;', approve)
        self.assertIn(f'trusted) body="{da.TRUSTED_APPROVAL_BODY}" ;;', approve)
        self.assertEqual(da.RULE_BODIES, (da.ADMIN_APPROVAL_BODY, da.TRUSTED_APPROVAL_BODY))

    def test_every_run_of_the_script_gets_the_trusted_author_list(self):
        for text in (job(APPROVAL, "admin"), job(APPROVAL, "devflow"), job(SWEEP, "sweep")):
            self.assertIn("AUTO_APPROVE_LOGINS: ${{ vars.AUTO_APPROVE_LOGINS }}", text)

    def test_8d_every_action_is_pinned_and_github_token_never_writes(self):
        for path in (APPROVAL, SWEEP):
            text = path.read_text()
            for ref in re.findall(r"uses:\s*(\S+)", text):
                with self.subTest(path=path.name, uses=ref):
                    self.assertRegex(ref, r"@[0-9a-f]{40}$")
            grants = re.findall(r"^\s+([a-z-]+):\s*write\b", text, re.M)
            self.assertEqual([g for g in grants if not g.startswith("permission-")], [], path.name)

    def test_the_devflow_jobs_check_the_key_and_the_bot_login_first(self):
        for text in (job(APPROVAL, "devflow"), job(SWEEP, "sweep")):
            self.assertIn("name: devflow-approver", text)
            self.assertLess(text.index("Fail without the approver App"), text.index("create-github-app-token"))
            self.assertIn("DEVFLOW_APPROVER_BOT: ${{ vars.DEVFLOW_APPROVER_BOT }}", text)
            self.assertIn("GH_TOKEN: ${{ steps.approver.outputs.token }}", text)

    def test_4f_no_workflow_or_script_writes_repository_variables(self):
        # The digest once switched APPROVAL_MODE_TIGHT off with a variables token.
        for path in sorted((ROOT / ".github").rglob("*")):
            if path.suffix in {".yml", ".yaml", ".py", ".mjs", ".js", ".sh"} and not path.name.startswith("test_"):
                with self.subTest(path=str(path.relative_to(ROOT))):
                    text = path.read_text()
                    self.assertNotIn("DEVFLOW_VARS_TOKEN", text)
                    self.assertNotRegex(text, r"actions/variables")


if __name__ == "__main__":
    unittest.main()
