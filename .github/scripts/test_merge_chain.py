#!/usr/bin/env python3
"""Stdlib-only tests for merge_chain."""

import sys
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
import merge_chain as mc  # noqa: E402

REPO = "org/repo"


def commit(message, *parents):
    return {"commit": {"message": message}, "parents": [{"sha": p} for p in parents]}


def fake(commits, merge_base="base"):
    def get(path):
        if "/compare/" in path:
            return {"merge_base_commit": {"sha": merge_base}}
        return commits[path.rsplit("/", 1)[1]]

    return get


class MembersTests(unittest.TestCase):
    def test_members_come_from_merge_commits_newest_first(self):
        get = fake({
            "m2": commit(mc.merge_subject(12, "org", "b") + "\n\ntitle", "m1", "h12"),
            "m1": commit(mc.merge_subject(11, "org", "a"), "base", "h11"),
        })
        self.assertEqual(mc.members(get, REPO, "base", "m2"), [(12, "h12"), (11, "h11")])
        self.assertEqual(mc.landed_base(get, REPO, "dev", "m2"), "base")

    def test_a_non_merge_commit_breaks_the_chain(self):
        for bad in (commit("fix: x", "base"), commit("Squash #12", "base", "h"), commit("Merge pull request #12 x", "base")):
            with self.subTest(bad=bad["commit"]["message"]):
                with self.assertRaises(mc.NotAChain):
                    mc.members(fake({"m": bad}), REPO, "base", "m")

    def test_a_chain_longer_than_the_limit_fails(self):
        commits = {f"m{i}": commit(mc.merge_subject(i, "o", "b"), f"m{i - 1}" if i else "base", f"h{i}") for i in range(4)}
        with self.assertRaises(mc.NotAChain):
            mc.members(fake(commits), REPO, "base", "m3", limit=3)
        self.assertEqual(len(mc.members(fake(commits), REPO, "base", "m3", limit=4)), 4)

    def test_the_default_limit_allows_a_deep_queue(self):
        def chain(length):
            return {
                f"m{i}": commit(
                    mc.merge_subject(i, "o", "b"), f"m{i - 1}" if i else "base", f"h{i}"
                )
                for i in range(length)
            }

        self.assertEqual(mc.MAX_MEMBERS, 100)
        found = mc.members(fake(chain(66)), REPO, "base", "m65")
        self.assertEqual(found[0], (65, "h65"))
        self.assertEqual(len(found), 66)
        self.assertEqual(len(mc.members(fake(chain(100)), REPO, "base", "m99")), 100)
        with self.assertRaises(mc.NotAChain):
            mc.members(fake(chain(101)), REPO, "base", "m100")

    def test_with_an_author_every_merge_must_be_signed_by_github_for_it(self):
        def signed(message, *parents, verified=True, committer="web-flow", author="train[bot]", kind="Bot"):
            return {
                **commit(message, *parents),
                "commit": {"message": message, "verification": {"verified": verified}},
                "committer": {"login": committer},
                "author": {"login": author, "type": kind},
            }

        subject = mc.merge_subject(11, "org", "a")
        good = signed(subject, "base", "h11")
        self.assertEqual(mc.members(fake({"m": good}), REPO, "base", "m", author="train"), [(11, "h11")])
        # Without an author nothing is checked, as before.
        self.assertEqual(mc.members(fake({"m": commit(subject, "base", "h11")}), REPO, "base", "m"), [(11, "h11")])
        for bad in (
            signed(subject, "base", "h11", verified=False),
            signed(subject, "base", "h11", committer="mallory"),
            signed(subject, "base", "h11", author="mallory"),
            # A person who renamed to the bot's plain login.
            signed(subject, "base", "h11", author="train", kind="User"),
            commit(subject, "base", "h11"),
        ):
            with self.subTest(bad=bad):
                with self.assertRaises(mc.NotAChain):
                    mc.members(fake({"m": bad}), REPO, "base", "m", author="train[bot]")
        self.assertFalse(mc.signed_by(good, ""))

    def test_the_subject_the_train_writes_matches(self):
        self.assertEqual(mc.MERGE_SUBJECT.match(mc.merge_subject(4493, "org", "chore/x"))[1], "4493")


if __name__ == "__main__":
    unittest.main()
