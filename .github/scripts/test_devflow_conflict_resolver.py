#!/usr/bin/env python3
"""Unit tests for .github/scripts/devflow_conflict_resolver.py."""

from __future__ import annotations

import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
import devflow_conflict_resolver as resolver  # noqa: E402


def _git(cwd: Path, *args: str) -> str:
    proc = subprocess.run(
        ["git", *args],
        cwd=str(cwd),
        capture_output=True,
        text=True,
        check=True,
    )
    return proc.stdout.strip()


def _init_repo(tmp: Path) -> Path:
    repo = tmp / "repo"
    repo.mkdir()
    _git(repo, "init", "-b", "dev")
    _git(repo, "config", "user.name", "Test Bot")
    _git(repo, "config", "user.email", "test@example.com")
    return repo


def _commit_file(repo: Path, rel: str, content: str, message: str) -> str:
    full = repo / rel
    full.parent.mkdir(parents=True, exist_ok=True)
    full.write_text(content, encoding="utf-8")
    _git(repo, "add", rel)
    _git(repo, "commit", "-m", message)
    return _git(repo, "rev-parse", "HEAD")


class DevflowConflictResolverTests(unittest.TestCase):
    def test_clean_merge_dry_run_and_apply(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            repo = _init_repo(Path(td))
            _commit_file(repo, "README.md", "base\n", "base")
            _git(repo, "checkout", "-b", "pr-branch")
            _commit_file(repo, "pr_file.txt", "from pr\n", "add pr file")
            _git(repo, "checkout", "dev")
            _commit_file(repo, "dev_file.txt", "from dev\n", "add dev file")
            _git(repo, "checkout", "pr-branch")

            dry = resolver.resolve_conflicts(
                repo, base_ref="dev", head_ref="HEAD", apply=False
            )
            self.assertEqual(dry.outcome, "clean_merge")
            self.assertTrue(dry.guardrails_passed)
            self.assertEqual(dry.merge_commit_sha, "")

            applied = resolver.resolve_conflicts(
                repo, base_ref="dev", head_ref="HEAD", apply=True
            )
            self.assertEqual(applied.outcome, "clean_merge")
            self.assertTrue(applied.guardrails_passed)
            self.assertTrue(applied.merge_commit_sha)
            # Confirm --no-ff merge commit has 2 parents and both files exist.
            parents = _git(repo, "rev-list", "--parents", "-n", "1", "HEAD").split()
            self.assertEqual(len(parents), 3)
            self.assertTrue((repo / "dev_file.txt").is_file())
            self.assertTrue((repo / "pr_file.txt").is_file())

    def test_ee_overlay_known_failures_union_sort_dedup(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            repo = _init_repo(Path(td))
            rel = ".github/ee-overlay-known-failures.txt"
            _commit_file(
                repo,
                rel,
                "# Known overlay failures\n\ntests/test_a.py::test_1\ntests/test_removed.py::test_old\n",
                "base overlay list",
            )
            _git(repo, "checkout", "-b", "pr-overlay")
            _commit_file(
                repo,
                rel,
                "# Known overlay failures\n\ntests/test_a.py::test_1\ntests/test_pr.py::test_new\n",
                "pr updates overlay list",
            )
            _git(repo, "checkout", "dev")
            _commit_file(
                repo,
                rel,
                "# Known overlay failures\n\ntests/test_a.py::test_1\ntests/test_dev.py::test_other\ntests/test_removed.py::test_old\n",
                "dev updates overlay list",
            )
            _git(repo, "checkout", "pr-overlay")

            plan = resolver.resolve_conflicts(
                repo, base_ref="dev", head_ref="HEAD", apply=True
            )
            self.assertEqual(plan.outcome, "resolved_tier1")
            self.assertTrue(plan.guardrails_passed)
            self.assertIn(f"union_sort:{rel}", plan.tier1_actions)
            merged_lines = (repo / rel).read_text(encoding="utf-8").splitlines()
            self.assertEqual(
                merged_lines,
                [
                    "# Known overlay failures",
                    "",
                    "tests/test_a.py::test_1",
                    "tests/test_dev.py::test_other",
                    "tests/test_pr.py::test_new",
                ],
            )

    def test_django_migration_collision_auto_renumber_and_dependency_rewrite(
        self,
    ) -> None:
        with tempfile.TemporaryDirectory() as td:
            repo = _init_repo(Path(td))
            _commit_file(
                repo,
                "futureagi/accounts/migrations/0043_prev.py",
                "from django.db import migrations\nclass Migration(migrations.Migration):\n    dependencies = []\n",
                "base 0043",
            )
            _git(repo, "checkout", "-b", "pr-mig")
            _commit_file(
                repo,
                "futureagi/accounts/migrations/0044_pr_feature.py",
                (
                    "from django.db import migrations\n"
                    "class Migration(migrations.Migration):\n"
                    '    dependencies = [("accounts", "0043_prev")]\n'
                    "    operations = []\n"
                ),
                "pr adds 0044",
            )
            _commit_file(
                repo,
                "futureagi/accounts/migrations/0045_pr_followup.py",
                (
                    "from django.db import migrations\n"
                    "class Migration(migrations.Migration):\n"
                    '    dependencies = [("accounts", "0044_pr_feature")]\n'
                    "    operations = []\n"
                ),
                "pr adds 0045",
            )
            _git(repo, "checkout", "dev")
            _commit_file(
                repo,
                "futureagi/accounts/migrations/0044_dev_merged.py",
                (
                    "from django.db import migrations\n"
                    "class Migration(migrations.Migration):\n"
                    '    dependencies = [("accounts", "0043_prev")]\n'
                    "    operations = []\n"
                ),
                "dev merges 0044",
            )
            _git(repo, "checkout", "pr-mig")

            dry = resolver.resolve_conflicts(
                repo, base_ref="dev", head_ref="HEAD", apply=False
            )
            self.assertEqual(dry.outcome, "resolved_tier1")
            self.assertEqual(len(dry.migration_renames), 2)
            self.assertEqual(dry.migration_renames[0].new_name, "0045_pr_feature")
            self.assertEqual(dry.migration_renames[1].new_name, "0046_pr_followup")

            applied = resolver.resolve_conflicts(
                repo, base_ref="dev", head_ref="HEAD", apply=True
            )
            self.assertEqual(applied.outcome, "resolved_tier1")
            self.assertTrue(applied.guardrails_passed)

            mig_dir = repo / "futureagi/accounts/migrations"
            self.assertFalse((mig_dir / "0044_pr_feature.py").exists())
            self.assertTrue((mig_dir / "0044_dev_merged.py").exists())
            self.assertTrue((mig_dir / "0045_pr_feature.py").exists())
            self.assertTrue((mig_dir / "0046_pr_followup.py").exists())

            c45 = (mig_dir / "0045_pr_feature.py").read_text(encoding="utf-8")
            c46 = (mig_dir / "0046_pr_followup.py").read_text(encoding="utf-8")
            self.assertIn('("accounts", "0044_dev_merged")', c45)
            self.assertIn('("accounts", "0045_pr_feature")', c46)

    def test_reserved_tracer_0158_prefix_is_skipped(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            repo = _init_repo(Path(td))
            _commit_file(
                repo,
                "futureagi/tracer/migrations/0156_base.py",
                "from django.db import migrations\nclass Migration(migrations.Migration):\n    dependencies = []\n",
                "base 0156",
            )
            _git(repo, "checkout", "-b", "pr-tracer")
            _commit_file(
                repo,
                "futureagi/tracer/migrations/0157_pr_span.py",
                'from django.db import migrations\nclass Migration(migrations.Migration):\n    dependencies = [("tracer", "0156_base")]\n',
                "pr 0157",
            )
            _git(repo, "checkout", "dev")
            _commit_file(
                repo,
                "futureagi/tracer/migrations/0157_dev_span.py",
                'from django.db import migrations\nclass Migration(migrations.Migration):\n    dependencies = [("tracer", "0156_base")]\n',
                "dev 0157",
            )
            _git(repo, "checkout", "pr-tracer")

            applied = resolver.resolve_conflicts(
                repo, base_ref="dev", head_ref="HEAD", apply=True
            )
            self.assertEqual(applied.outcome, "resolved_tier1")
            self.assertEqual(applied.migration_renames[0].new_name, "0159_pr_span")
            self.assertFalse(
                (repo / "futureagi/tracer/migrations/0158_pr_span.py").exists()
            )
            self.assertTrue(
                (repo / "futureagi/tracer/migrations/0159_pr_span.py").exists()
            )

    def test_unresolvable_semantic_conflict_routes_to_needs_human(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            repo = _init_repo(Path(td))
            _commit_file(repo, "futureagi/simulate/foo.py", "x = 1\n", "base")
            _git(repo, "checkout", "-b", "pr-sem")
            _commit_file(repo, "futureagi/simulate/foo.py", "x = 2\n", "pr change")
            _git(repo, "checkout", "dev")
            _commit_file(repo, "futureagi/simulate/foo.py", "x = 3\n", "dev change")
            _git(repo, "checkout", "pr-sem")

            plan = resolver.resolve_conflicts(
                repo, base_ref="dev", head_ref="HEAD", apply=True
            )
            self.assertEqual(plan.outcome, "needs_human")
            self.assertEqual(plan.unresolved_files, ["futureagi/simulate/foo.py"])
            self.assertIn("Manual Resolution Required", plan.comment_markdown)
            # Ensure merge was cleanly aborted.
            self.assertEqual(_git(repo, "status", "--porcelain"), "")

    def test_sensitive_path_conflict_refuses_semantic_hook(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            repo = _init_repo(Path(td))
            rel = "futureagi/accounts/authentication.py"
            _commit_file(repo, rel, "MODE = 'a'\n", "base")
            _git(repo, "checkout", "-b", "pr-auth")
            _commit_file(repo, rel, "MODE = 'b'\n", "pr auth")
            _git(repo, "checkout", "dev")
            _commit_file(repo, rel, "MODE = 'c'\n", "dev auth")
            _git(repo, "checkout", "pr-auth")

            plan = resolver.resolve_conflicts(
                repo,
                base_ref="dev",
                head_ref="HEAD",
                apply=True,
                semantic_hook_cmd="true",
            )
            self.assertEqual(plan.outcome, "needs_human")
            self.assertEqual(plan.reason, "sensitive_path_conflict")
            self.assertEqual(plan.sensitive_conflicts, [rel])

    def test_should_skip_draft_fork_and_needs_human_prs(self) -> None:
        self.assertEqual(
            resolver.should_skip_pr({"draft": True, "state": "open"}), "pr_is_draft"
        )
        self.assertEqual(
            resolver.should_skip_pr(
                {"draft": False, "state": "open", "labels": [{"name": "needs-human"}]}
            ),
            "has_needs_human_label",
        )
        self.assertEqual(
            resolver.should_skip_pr(
                {
                    "draft": False,
                    "state": "open",
                    "base": {"repo": {"full_name": "future-agi/future-agi"}},
                    "head": {"repo": {"full_name": "someone/future-agi"}},
                }
            ),
            "fork_pr_not_writable",
        )
        for protected in ("dev", "main", "pre-prod"):
            self.assertEqual(
                resolver.should_skip_pr(
                    {
                        "draft": False,
                        "state": "open",
                        "head": {
                            "ref": protected,
                            "repo": {"full_name": "future-agi/future-agi"},
                        },
                        "base": {"repo": {"full_name": "future-agi/future-agi"}},
                    }
                ),
                "protected_head_branch",
            )
        self.assertIsNone(
            resolver.should_skip_pr(
                {
                    "draft": False,
                    "state": "open",
                    "labels": [{"name": "train:conflict"}],
                    "base": {"repo": {"full_name": "future-agi/future-agi"}},
                    "head": {
                        "ref": "feat/example",
                        "repo": {"full_name": "future-agi/future-agi"},
                    },
                }
            )
        )


if __name__ == "__main__":
    unittest.main()
