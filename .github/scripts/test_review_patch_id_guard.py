"""Unit and real-git integration tests for review_patch_id_guard.py."""

from __future__ import annotations

import os
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import review_patch_id_guard as guard


def _git(repo: Path, *args: str) -> str:
    proc = subprocess.run(
        ["git", "-C", str(repo), *args],
        capture_output=True,
        text=True,
        check=True,
    )
    return proc.stdout.strip()


def _init_repo(tmp: Path) -> tuple[Path, str]:
    repo = tmp / "repo"
    repo.mkdir()
    _git(repo, "init", "-b", "dev")
    _git(repo, "config", "user.name", "Test")
    _git(repo, "config", "user.email", "test@example.com")
    (repo / "a.txt").write_text("base-a\n", encoding="utf-8")
    (repo / "b.txt").write_text("base-b\n", encoding="utf-8")
    _git(repo, "add", ".")
    _git(repo, "commit", "-m", "base")
    return repo, _git(repo, "rev-parse", "HEAD")


class ReviewPatchIdGuardTests(unittest.TestCase):
    def test_no_approval_yet_passes(self):
        with tempfile.TemporaryDirectory() as td:
            repo, base_sha = _init_repo(Path(td))
            ok, msg = guard.evaluate_guard(
                repo_dir=str(repo),
                base_ref="dev",
                head_sha=base_sha,
                reviews=[
                    {
                        "state": "COMMENTED",
                        "user": {"login": "alice"},
                        "commit_id": base_sha,
                    }
                ],
            )
            self.assertTrue(ok, msg)
            self.assertIn("No active approval", msg)

    def test_approval_on_current_head_passes(self):
        with tempfile.TemporaryDirectory() as td:
            repo, base_sha = _init_repo(Path(td))
            ok, msg = guard.evaluate_guard(
                repo_dir=str(repo),
                base_ref="dev",
                head_sha=base_sha,
                reviews=[
                    {
                        "state": "APPROVED",
                        "user": {"login": "alice"},
                        "commit_id": base_sha,
                    }
                ],
            )
            self.assertTrue(ok, msg)
            self.assertIn("matches current head", msg)

    def test_clean_base_merge_after_approval_passes_via_patch_id(self):
        with tempfile.TemporaryDirectory() as td:
            repo, _ = _init_repo(Path(td))
            _git(repo, "checkout", "-b", "feat")
            (repo / "a.txt").write_text("base-a\nfeat-line\n", encoding="utf-8")
            _git(repo, "commit", "-am", "feat change")
            approved_sha = _git(repo, "rev-parse", "HEAD")

            # Unrelated commit lands on dev.
            _git(repo, "checkout", "dev")
            (repo / "b.txt").write_text("base-b\ndev-line\n", encoding="utf-8")
            _git(repo, "commit", "-am", "dev change")

            # Clean merge of dev into feat creates a new head SHA with identical effective diff.
            _git(repo, "checkout", "feat")
            _git(repo, "merge", "--no-edit", "dev")
            head_sha = _git(repo, "rev-parse", "HEAD")
            self.assertNotEqual(approved_sha, head_sha)

            ok, msg = guard.evaluate_guard(
                repo_dir=str(repo),
                base_ref="dev",
                head_sha=head_sha,
                reviews=[
                    {
                        "state": "APPROVED",
                        "user": {"login": "alice"},
                        "commit_id": approved_sha,
                    }
                ],
            )
            self.assertTrue(ok, msg)
            self.assertIn("unchanged", msg)

    def test_code_push_after_approval_fails(self):
        with tempfile.TemporaryDirectory() as td:
            repo, _ = _init_repo(Path(td))
            _git(repo, "checkout", "-b", "feat")
            (repo / "a.txt").write_text("base-a\nfeat-line\n", encoding="utf-8")
            _git(repo, "commit", "-am", "feat change")
            approved_sha = _git(repo, "rev-parse", "HEAD")

            (repo / "a.txt").write_text(
                "base-a\nfeat-line\nextra-unreviewed\n", encoding="utf-8"
            )
            _git(repo, "commit", "-am", "post-approval edit")
            head_sha = _git(repo, "rev-parse", "HEAD")

            ok, msg = guard.evaluate_guard(
                repo_dir=str(repo),
                base_ref="dev",
                head_sha=head_sha,
                reviews=[
                    {
                        "state": "APPROVED",
                        "user": {"login": "alice"},
                        "commit_id": approved_sha,
                    }
                ],
            )
            self.assertFalse(ok, msg)
            self.assertIn("re-review required", msg)

    def test_changes_requested_or_dismissed_clears_prior_approval(self):
        reviews = [
            {"state": "APPROVED", "user": {"login": "alice"}, "commit_id": "aaa"},
            {"state": "COMMENTED", "user": {"login": "alice"}, "commit_id": "aaa"},
            {
                "state": "CHANGES_REQUESTED",
                "user": {"login": "alice"},
                "commit_id": "bbb",
            },
        ]
        self.assertEqual(guard.latest_active_approvals(reviews), [])

        reviews_dismissed = [
            {"state": "APPROVED", "user": {"login": "bob"}, "commit_id": "aaa"},
            {"state": "DISMISSED", "user": {"login": "bob"}, "commit_id": "aaa"},
        ]
        self.assertEqual(guard.latest_active_approvals(reviews_dismissed), [])

    def test_unreachable_approved_sha_fails_closed(self):
        with tempfile.TemporaryDirectory() as td:
            repo, base_sha = _init_repo(Path(td))
            ok, msg = guard.evaluate_guard(
                repo_dir=str(repo),
                base_ref="dev",
                head_sha=base_sha,
                reviews=[
                    {
                        "state": "APPROVED",
                        "user": {"login": "alice"},
                        "commit_id": "deadbeef" * 5,
                    }
                ],
            )
            self.assertFalse(ok, msg)
            self.assertIn("Re-review required", msg)


if __name__ == "__main__":
    unittest.main()
