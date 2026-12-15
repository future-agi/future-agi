"""Release pointer derivation, against a local Git fixture of a release's topology.

The fixture reproduces how #4548 met main: a dev to main release merge (main's
tip, second parent = the released dev commit), release-please's version commit on
top of it, and the pull request merge commit GitHub tests. Nothing here reaches
the network: the "origin" is a local repository.
"""

import contextlib
import importlib.util
import io
import os
import shutil
import subprocess
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

SPEC = importlib.util.spec_from_file_location("release_pointer", Path(__file__).with_name("release-pointer.py"))
pointer = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(pointer)
HEAD = "release-please--branches--main"
GIT_ENV = {
    "GIT_AUTHOR_NAME": "CI", "GIT_AUTHOR_EMAIL": "ci@example.invalid",
    "GIT_COMMITTER_NAME": "CI", "GIT_COMMITTER_EMAIL": "ci@example.invalid",
    "GIT_CONFIG_GLOBAL": os.devnull, "GIT_CONFIG_NOSYSTEM": "1",
}


def git(repo, *args):
    return subprocess.run(
        ["git", "-C", str(repo), *args], check=True, capture_output=True, text=True,
        env={**os.environ, **GIT_ENV},
    ).stdout.strip()


def commit(repo, name, message=None):
    (repo / name).write_text(name)
    git(repo, "add", name)
    git(repo, "commit", "-qm", message or name)
    return git(repo, "rev-parse", "HEAD")


def merge(repo, onto, other, message):
    git(repo, "checkout", "-q", "--detach", onto)
    git(repo, "merge", "-q", "--no-ff", "-m", message, other)
    return git(repo, "rev-parse", "HEAD")


class Fixture:
    """origin: main A, dev D; main's tip is a merge of D (or a plain commit)."""

    def __init__(self, root, *, tip="release", subject=None):
        self.origin = root / "origin"
        self.origin.mkdir()
        git(self.origin, "init", "-q", "-b", "main")
        git(self.origin, "config", "uploadpack.allowAnySHA1InWant", "true")
        base = commit(self.origin, "base")
        git(self.origin, "checkout", "-q", "-b", "dev")
        self.released = commit(self.origin, "feature")
        if tip == "release":
            subject = f"Merge pull request #5136 from future-agi/release/dev-{self.released[:9]}"
            self.tip = merge(self.origin, base, self.released, subject)
        elif tip == "stale-subject":  # a release merge naming a different pointer
            self.tip = merge(self.origin, base, self.released, "Merge pull request #5136 from future-agi/release/dev-000000000")
        elif tip == "release-please":  # e.g. #4548's own merge, now main's tip
            subject = "Merge pull request #4548 from future-agi/release-please--branches--main"
            self.tip = merge(self.origin, base, self.released, subject)
        elif tip == "release-line":  # a release train merge of a release line
            subject = "Merge pull request #5136 from future-agi/release/v1.67"
            self.tip = merge(self.origin, base, self.released, subject)
        elif tip == "release-line-single-parent":  # the same subject on a plain commit
            git(self.origin, "checkout", "-q", "--detach", base)
            self.tip = commit(self.origin, "hotfix", "Merge pull request #5136 from future-agi/release/v1.67")
        elif tip == "subject":  # a release merge with the given subject
            self.tip = merge(self.origin, base, self.released, subject)
        else:  # a single-parent commit on main
            git(self.origin, "checkout", "-q", "--detach", base)
            self.tip = commit(self.origin, "hotfix")
        git(self.origin, "checkout", "-q", "-b", HEAD)
        version = commit(self.origin, "CHANGELOG.md")
        self.tested = merge(self.origin, self.tip, version, "Merge release-please into main")

    def shallow_clone(self, root):
        clone = root / "clone"
        git(root, "clone", "-q", "--depth=1", "--no-checkout", self.origin.as_uri(), str(clone))
        git(clone, "fetch", "-q", "--depth=1", "origin", self.tested)
        return clone


class DeriveTests(unittest.TestCase):
    def setUp(self):
        self.root = Path(tempfile.mkdtemp(prefix="release-pointer-"))
        self.addCleanup(shutil.rmtree, self.root, ignore_errors=True)

    def test_release_please_into_main_names_the_released_dev_commit(self):
        fixture = Fixture(self.root)
        derived = pointer.derive(fixture.origin, "pull_request", HEAD, "main", fixture.tested, fetch=False)
        self.assertEqual(derived, f"release/dev-{fixture.released[:9]}")

    def test_depth_one_checkout_is_deepened_before_reading_parents(self):
        fixture = Fixture(self.root)
        clone = fixture.shallow_clone(self.root)
        # A depth-1 checkout records no parents: reading them without fetching fails.
        with self.assertRaisesRegex(pointer.PointerError, "two parents, found 0"):
            pointer.derive(clone, "pull_request", HEAD, "main", fixture.tested, fetch=False)
        derived = pointer.derive(clone, "pull_request", HEAD, "main", fixture.tested)
        self.assertEqual(derived, f"release/dev-{fixture.released[:9]}")

    def test_main_tip_that_is_not_a_release_train_merge_fails(self):
        for tip in ("single-parent", "release-please", "stale-subject"):
            with self.subTest(tip=tip):
                root = self.root / tip
                root.mkdir()
                fixture = Fixture(root, tip=tip)
                with self.assertRaisesRegex(pointer.PointerError, f"main's tip {fixture.tip} .* must follow a train merge"):
                    pointer.derive(fixture.origin, "pull_request", HEAD, "main", fixture.tested, fetch=False)

    def test_main_tip_that_merges_a_release_line_is_refused_by_name(self):
        for tip in ("release-line", "release-line-single-parent"):
            with self.subTest(tip=tip):
                root = self.root / tip
                root.mkdir()
                fixture = Fixture(root, tip=tip)
                with self.assertRaisesRegex(
                    pointer.PointerError, f"main's tip {fixture.tip} .* merges the release line release/v1\\.67,"
                ):
                    pointer.derive(fixture.origin, "pull_request", HEAD, "main", fixture.tested, fetch=False)

    def test_release_line_subjects_follow_the_same_table(self):
        for number, (line, named) in enumerate((
            ("release/v1.67", True),
            ("release/v10.0", True),
            ("release/v1.67.0", False),
            ("release/v0.0.0", False),
            ("release/v1", False),
            ("release/v1.67-rc", False),
            ("release/v1.6" + chr(0x667), False),  # Arabic-Indic digit seven
            ("release/vx.y", False),
        )):
            with self.subTest(line=line):
                root = self.root / f"subject-{number}"
                root.mkdir()
                subject = f"Merge pull request #5136 from future-agi/{line}"
                fixture = Fixture(root, tip="subject", subject=subject)
                message = "merges the release line " + line.replace(".", "\\.") if named else "is not a release train merge"
                with self.assertRaisesRegex(pointer.PointerError, message) as raised:
                    pointer.derive(fixture.origin, "pull_request", HEAD, "main", fixture.tested, fetch=False)
                self.assertEqual("merges the release line" in str(raised.exception), named)

    def test_commit_under_test_must_be_a_merge(self):
        fixture = Fixture(self.root)
        with self.assertRaisesRegex(pointer.PointerError, "two parents, found 1"):
            pointer.derive(fixture.origin, "pull_request", HEAD, "main", fixture.released, fetch=False)

    def test_abbreviated_or_missing_sha_fails(self):
        for tested in ("", "5ed0640ef", "release/dev-5ed0640ef"):
            with self.subTest(tested=tested), self.assertRaisesRegex(pointer.PointerError, "full SHA"):
                pointer.derive(self.root, "pull_request", HEAD, "main", tested, fetch=False)

    def test_other_events_heads_and_bases_keep_the_existing_order(self):
        missing = self.root / "not-a-repository"  # never read: these return before any git call
        for event, head, base in (
            ("pull_request", "feature/x", "main"),
            ("pull_request", "feature/x", "dev"),
            ("pull_request", HEAD, "dev"),
            ("merge_group", "", "dev"),
            ("push", "", ""),
            ("workflow_dispatch", HEAD, ""),
            ("pull_request_target", HEAD, "main"),
            ("pull_request", "release/v1.67", "dev"),
            ("pull_request_target", "release/v1.67", "main"),
            ("push", "release/v1.67", ""),
            ("pull_request", "release/v1.67.0", "main"),
        ):
            with self.subTest(event=event, head=head, base=base):
                self.assertEqual(pointer.derive(missing, event, head, base, "a" * 40), "")

    def test_a_release_line_into_main_is_refused_not_paired_by_name(self):
        missing = self.root / "not-a-repository"  # never read: the refusal comes before any git call
        for head in ("release/v1.67", "release/v10.0"):
            with self.subTest(head=head), self.assertRaisesRegex(
                pointer.PointerError, f"{head.replace('.', '[.]')} into main pairs its satellites only at"
            ):
                pointer.derive(missing, "pull_request", head, "main", "a" * 40)


class MainTests(unittest.TestCase):
    def run_main(self, env):
        with tempfile.NamedTemporaryFile("r", suffix=".out") as output, \
                patch.dict(os.environ, {**env, "GITHUB_OUTPUT": output.name}, clear=False), \
                contextlib.redirect_stdout(io.StringIO()) as stdout:
            code = pointer.main()
            return code, Path(output.name).read_text(), stdout.getvalue()

    def test_ordinary_pull_request_writes_an_empty_pointer(self):
        code, output, _ = self.run_main(
            {"GITHUB_EVENT_NAME": "pull_request", "HEAD": "fix/x", "BASE": "dev", "GITHUB_SHA": "a" * 40}
        )
        self.assertEqual((code, output), (0, "pointer=\n"))

    def test_failure_is_an_error_and_writes_nothing(self):
        code, output, stdout = self.run_main(
            {"GITHUB_EVENT_NAME": "pull_request", "HEAD": HEAD, "BASE": "main", "GITHUB_SHA": ""}
        )
        self.assertEqual((code, output), (1, ""))
        self.assertIn("::error::", stdout)


if __name__ == "__main__":
    with contextlib.redirect_stdout(io.StringIO()):
        unittest.main()
