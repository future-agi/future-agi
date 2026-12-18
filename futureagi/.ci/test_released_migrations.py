"""Credential-free checks for the released-migrations guard.

The guard compares the migration file names at the newest release tag with the
checked-out tree. A name a release shipped must still be there: a database
updated from that release keeps the migration it applied, and the updater
refuses a tree that no longer knows it. Every case here uses a real git
repository built in a temporary directory; nothing touches the network.
"""

import contextlib
import io
import os
import pathlib
import re
import subprocess
import sys
import tempfile
import unittest
from unittest import mock

HERE = pathlib.Path(__file__).resolve().parent
sys.path.insert(0, str(HERE))
import migration_leaves  # noqa: E402
import released_migrations  # noqa: E402

REPO = HERE.parents[1]
WAITLIST = "futureagi/accounts/migrations/0039_launch_waitlist.py"
WAITLIST_MERGE = (
    "futureagi/accounts/migrations/0044_merge_0039_launch_waitlist_and_0043.py"
)
BASE_FILES = {
    "futureagi/accounts/migrations/__init__.py": "",
    "futureagi/accounts/migrations/0001_initial.py": "x\n",
    "futureagi/simulate/migrations/__init__.py": "",
    "futureagi/simulate/migrations/0001_initial.py": "x\n",
}


class GitRepo:
    """A real repository. `commit` takes a path-to-text map; None deletes."""

    CONFIG = ("user.name=ci", "user.email=ci@example.invalid", "commit.gpgsign=false")

    def __init__(self, case, files=None):
        tmp = tempfile.TemporaryDirectory()
        case.addCleanup(tmp.cleanup)
        self.path = pathlib.Path(tmp.name)
        self.git("init", "-q", "-b", "dev")
        self.commit(BASE_FILES if files is None else files, "base")

    def git(self, *args, check=True):
        env = {**os.environ, "GIT_CONFIG_GLOBAL": os.devnull}
        env["GIT_CONFIG_NOSYSTEM"] = "1"
        command = ["git", "-C", str(self.path)]
        for item in self.CONFIG:
            command += ["-c", item]
        done = subprocess.run(
            [*command, *args], capture_output=True, text=True, env=env, check=check
        )
        return done.stdout.strip()

    def commit(self, files, subject="change"):
        for name, text in files.items():
            target = self.path / name
            if text is None:
                target.unlink()
                continue
            target.parent.mkdir(parents=True, exist_ok=True)
            target.write_text(text)
        self.git("add", "-A")
        self.git("commit", "-q", "--allow-empty", "-m", subject)
        return self.git("rev-parse", "HEAD")

    def tag(self, name, annotated=False):
        if annotated:
            self.git("tag", "-a", "-m", name, name)
        else:
            self.git("tag", name)

    def release(self, name, files=None, annotated=False, move_on=True):
        """Commit, tag it, and by default move on with another commit, so HEAD
        is not the tag. A release gate runs with HEAD at the tag: move_on=False."""
        self.commit(files or {}, f"release {name}")
        self.tag(name, annotated)
        if move_on:
            self.commit({}, f"after {name}")

    def pull_request(self, files, number=1):
        """Merge a branch that started at the current commit into it, the way
        GitHub builds refs/pull/N/merge: first parent the base, second the head."""
        base = self.git("rev-parse", "HEAD")
        self.git("checkout", "-q", "-b", f"pr-{number}", base)
        head = self.commit(files, f"pr {number}")
        self.git("checkout", "-q", "-B", f"merge-{number}", base)
        self.git("merge", "-q", "--no-ff", "-m", f"Merge pr {number}", f"pr-{number}")
        return base, head

    def clone(self, case, depth=None):
        tmp = tempfile.TemporaryDirectory()
        case.addCleanup(tmp.cleanup)
        target = pathlib.Path(tmp.name) / "clone"
        args = ["git", "clone", "-q", "--no-local", "--no-tags"]
        if depth:
            args += ["--depth", str(depth)]
        subprocess.run(
            [*args, f"file://{self.path}", str(target)],
            check=True,
            capture_output=True,
            env={
                **os.environ,
                "GIT_CONFIG_GLOBAL": os.devnull,
                "GIT_CONFIG_NOSYSTEM": "1",
            },
        )
        return target


def run(path, *options):
    out, err = io.StringIO(), io.StringIO()
    with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
        code = released_migrations.main(["--repo", str(path), *options])
    return code, out.getvalue() + err.getvalue()


def strict(path, *options):
    return run(path, "--event", "push", *options)


class Incident:
    """The #11706 shape: a release shipped two migrations, dev lost both."""

    def __init__(self, case):
        self.repo = GitRepo(case)
        before = self.repo.git("rev-parse", "HEAD")
        self.repo.release("v1.67.0", {WAITLIST: "x\n"})
        self.repo.release("v1.68.0", {WAITLIST_MERGE: "x\n"})
        # dev, before the fix: it never had either file
        self.repo.git("checkout", "-q", "-b", "dev-before", before)
        self.repo.commit({"futureagi/accounts/models.py": "x\n"}, "dev moved on")


class StrictModeTest(unittest.TestCase):
    def test_the_incident_is_a_no_that_names_both_files_and_the_tag(self):
        incident = Incident(self)
        code, out = strict(incident.repo.path)
        self.assertEqual(code, 1, out)
        self.assertIn(WAITLIST, out)
        self.assertIn(WAITLIST_MERGE, out)
        self.assertIn("v1.68.0", out)

    def test_a_renamed_migration_is_a_no_that_names_the_old_file(self):
        repo = GitRepo(self)
        repo.release("v1.0.0", {"futureagi/accounts/migrations/0039_a.py": "x\n"})
        repo.commit(
            {
                "futureagi/accounts/migrations/0039_a.py": None,
                "futureagi/accounts/migrations/0039_b.py": "x\n",
            }
        )
        code, out = strict(repo.path)
        self.assertEqual(code, 1, out)
        self.assertIn("0039_a.py", out)
        self.assertNotIn("0039_b.py", out)

    def test_an_added_migration_or_an_identical_tree_passes(self):
        repo = GitRepo(self)
        repo.release("v1.0.0", {WAITLIST: "x\n"})
        self.assertEqual(strict(repo.path)[0], 0)
        repo.commit({"futureagi/accounts/migrations/0045_new.py": "x\n"})
        self.assertEqual(strict(repo.path)[0], 0)

    def test_a_deleted_app_folder_is_a_no_for_every_file_in_it(self):
        repo = GitRepo(self)
        repo.release("v1.0.0", {})
        repo.commit(
            {
                "futureagi/simulate/migrations/__init__.py": None,
                "futureagi/simulate/migrations/0001_initial.py": None,
            }
        )
        code, out = strict(repo.path)
        self.assertEqual(code, 1, out)
        self.assertIn("futureagi/simulate/migrations/0001_initial.py", out)

    def test_after_a_squash_removes_the_replaced_files_it_is_a_no(self):
        repo = GitRepo(self)
        repo.release(
            "v1.0.0",
            {
                "futureagi/accounts/migrations/0002_a.py": "x\n",
                "futureagi/accounts/migrations/0003_b.py": "x\n",
            },
        )
        repo.commit(
            {
                "futureagi/accounts/migrations/0002_squashed_0003.py": (
                    "replaces = [('accounts', '0002_a'), ('accounts', '0003_b')]\n"
                ),
                "futureagi/accounts/migrations/0002_a.py": None,
                "futureagi/accounts/migrations/0003_b.py": None,
            }
        )
        code, out = strict(repo.path)
        self.assertEqual(code, 1, out)
        self.assertIn("0002_a.py", out)
        self.assertIn("replaces", out)
        self.assertIn("update_rehearsal_shipping.py", out)
        self.assertIn("check_update_safety.py", out)

    def test_the_message_says_a_dev_push_run_tests_nothing_until_the_merge_back(self):
        incident = Incident(self)
        code, out = strict(incident.repo.path)
        self.assertEqual(code, 1)
        self.assertIn("merge the release back", out)
        self.assertIn("skipped", out)

    def test_a_push_to_main_and_an_unknown_event_both_run_strict(self):
        incident = Incident(self)
        for event in ("push", "schedule", "workflow_dispatch", "something_new"):
            code, out = run(incident.repo.path, "--event", event)
            self.assertEqual(code, 1, (event, out))


class NameRuleTest(unittest.TestCase):
    """The rule is Django's: a direct .py child of a migrations package."""

    def names(self, files):
        repo = GitRepo(self, {"futureagi/app/migrations/__init__.py": "", **files})
        return released_migrations.migration_names(repo.path, "HEAD")

    def test_unnumbered_and_five_digit_names_count(self):
        names = self.names(
            {
                "futureagi/app/migrations/initial.py": "x\n",
                "futureagi/app/migrations/feature_name.py": "x\n",
                "futureagi/app/migrations/10000_x.py": "x\n",
            }
        )
        self.assertEqual(
            names,
            {
                "futureagi/app/migrations/initial.py",
                "futureagi/app/migrations/feature_name.py",
                "futureagi/app/migrations/10000_x.py",
            },
        )

    def test_helpers_nested_files_and_non_packages_do_not_count(self):
        names = self.names(
            {
                "futureagi/app/migrations/_helper.py": "x\n",
                "futureagi/app/migrations/~tmp.py": "x\n",
                "futureagi/app/migrations/notes.txt": "x\n",
                "futureagi/app/migrations/sub/0001_x.py": "x\n",
                "futureagi/other/migrations/0001_x.py": "x\n",  # no __init__.py
                "futureagi/app/.hidden/migrations/__init__.py": "",
                "futureagi/app/.hidden/migrations/0001_x.py": "x\n",
                "futureagi/app/migrations/0002_ok.py": "x\n",
            }
        )
        self.assertEqual(names, {"futureagi/app/migrations/0002_ok.py"})

    def test_it_agrees_with_the_leaf_check_on_which_folders_are_migrations(self):
        files = {
            "futureagi/app/migrations/0001_x.py": "x\n",
            "futureagi/skip/node_modules/migrations/__init__.py": "",
            "futureagi/skip/node_modules/migrations/0001_x.py": "x\n",
            "futureagi/skip/__pycache__/migrations/__init__.py": "",
            "futureagi/skip/__pycache__/migrations/0001_x.py": "x\n",
            "futureagi/deep/a/b/migrations/__init__.py": "",
            "futureagi/deep/a/b/migrations/0001_x.py": "x\n",
        }
        repo = GitRepo(self, {"futureagi/app/migrations/__init__.py": "", **files})
        mine = {
            str(pathlib.PurePosixPath(p).parent)
            for p in released_migrations.migration_names(repo.path, "HEAD")
        }
        theirs = {
            pathlib.PurePosixPath(d.relative_to(repo.path).as_posix()).as_posix()
            for d in migration_leaves.migration_dirs(repo.path / "futureagi")
        }
        self.assertEqual(mine, theirs)

    def test_only_trees_are_read_never_file_contents(self):
        repo = GitRepo(self)
        repo.release("v1.0.0", {WAITLIST: "x\n"})
        seen = []
        real = released_migrations.run_git

        def spy(repo_path, *args, **kwargs):
            seen.append(args)
            return real(repo_path, *args, **kwargs)

        with mock.patch.object(released_migrations, "run_git", spy):
            strict(repo.path)
        self.assertTrue(seen)
        for args in seen:
            self.assertNotIn(args[0], ("show", "cat-file", "archive", "grep", "diff"))

    def test_a_filename_with_odd_characters_is_read_whole(self):
        names = self.names({"futureagi/app/migrations/0003_café x.py": "x\n"})
        self.assertIn("futureagi/app/migrations/0003_café x.py", names)


class TagTest(unittest.TestCase):
    def test_tags_sort_as_versions_not_as_text(self):
        repo = GitRepo(self)
        repo.release("v1.10.0", {WAITLIST: "x\n"})
        repo.commit({WAITLIST: None})
        repo.release("v1.9.0", {})
        # v1.9.0 sorts last as text, but v1.10.0 is newer
        code, out = strict(repo.path)
        self.assertEqual(code, 1, out)
        self.assertIn("v1.10.0", out)

    def test_preview_and_release_candidate_tags_are_not_releases(self):
        repo = GitRepo(self)
        repo.release("v1.0.0", {})
        repo.release("v1.0.1-pr2483.11b8626a0", {WAITLIST: "x\n"})
        repo.release("v1.1.0-rc.1", {WAITLIST_MERGE: "x\n"})
        repo.release("v2", {"futureagi/accounts/migrations/0050_x.py": "x\n"})
        repo.commit({WAITLIST: None, WAITLIST_MERGE: None})
        repo.commit({"futureagi/accounts/migrations/0050_x.py": None})
        code, out = strict(repo.path)
        self.assertEqual(code, 0, out)

    def test_a_prerelease_tag_run_is_compared_below_its_own_version(self):
        # v1.64.1-rc.1 is cut from the older line after v1.66.0 exists: it
        # never had what v1.65.0 and v1.66.0 added, and must not be held to it.
        repo = GitRepo(self)
        repo.release("v1.64.0", {})
        repo.release("v1.66.0", {WAITLIST: "x\n"})
        repo.git("checkout", "-q", "-b", "maintenance", "v1.64.0")
        repo.commit({}, "cut the prerelease")
        repo.tag("v1.64.1-rc.1")
        for ref in ("refs/tags/v1.64.1-rc.1", "refs/tags/v1.64.1-beta.2"):
            code, out = strict(repo.path, "--ref", ref)
            self.assertEqual(code, 0, (ref, out))
            self.assertIn("v1.64.0", out)
        # a branch push still compares with the newest release
        code, out = strict(repo.path, "--ref", "refs/heads/maintenance")
        self.assertEqual(code, 1, out)
        self.assertIn("v1.66.0", out)

    def test_the_tags_are_read_in_one_git_call(self):
        repo = GitRepo(self)
        for minor in range(12):
            repo.release(f"v1.{minor}.0", {})
        calls = []
        real = released_migrations.run_git

        def counting(path, *args):
            calls.append(args[0])
            return real(path, *args)

        with mock.patch.object(released_migrations, "run_git", counting):
            tags = released_migrations.release_tags(repo.path)
        self.assertEqual(len(tags), 12)
        self.assertEqual(calls, ["for-each-ref"])

    def test_a_release_tag_whose_tree_holds_no_migration_is_no_verdict(self):
        repo = GitRepo(self, files={"README.md": "x\n"})
        repo.release("v1.0.0", {})
        code, out = strict(repo.path)
        self.assertEqual(code, 2, out)

    def test_an_annotated_tag_reads_its_commit(self):
        repo = GitRepo(self)
        repo.release("v1.0.0", {WAITLIST: "x\n"}, annotated=True)
        repo.commit({WAITLIST: None})
        code, out = strict(repo.path)
        self.assertEqual(code, 1, out)
        self.assertIn(WAITLIST, out)

    def test_a_repository_without_a_release_tag_is_no_verdict(self):
        repo = GitRepo(self)
        code, out = strict(repo.path)
        self.assertEqual(code, 2, out)
        self.assertIn("tags", out)

    def test_a_folder_that_is_not_a_repository_is_no_verdict(self):
        with tempfile.TemporaryDirectory() as tmp:
            code, out = strict(tmp)
        self.assertEqual(code, 2, out)

    def test_a_tag_on_another_line_of_history_is_still_compared(self):
        # Release tags are not ancestors of dev (v1.66.0 to v1.68.0 today).
        repo = GitRepo(self)
        repo.git("checkout", "-q", "-b", "main")
        repo.release("v1.0.0", {WAITLIST: "x\n"})
        repo.git("checkout", "-q", "dev")
        repo.commit({"futureagi/accounts/models.py": "x\n"})
        self.assertFalse(
            subprocess.run(
                [
                    "git",
                    "-C",
                    str(repo.path),
                    "merge-base",
                    "--is-ancestor",
                    "v1.0.0",
                    "HEAD",
                ]
            ).returncode
            == 0
        )
        code, out = strict(repo.path)
        self.assertEqual(code, 1, out)

    def test_a_hotfix_release_is_compared_with_the_next_lower_tag(self):
        repo = GitRepo(self)
        repo.release("v1.67.0", {})
        repo.release("v1.68.0", {WAITLIST: "x\n"})
        # v1.67.1 is cut from v1.67.0's line, after v1.68.0 exists
        repo.git("checkout", "-q", "-b", "hotfix", "v1.67.0")
        repo.release(
            "v1.67.1",
            {"futureagi/accounts/migrations/0045_fix.py": "x\n"},
            move_on=False,
        )
        code, out = strict(repo.path)
        self.assertEqual(code, 0, out)  # not compared with v1.68.0's 0039
        self.assertIn("v1.67.0", out)

    def test_a_release_is_never_compared_with_itself(self):
        repo = GitRepo(self)
        repo.release("v1.67.0", {WAITLIST: "x\n"})
        repo.release("v1.68.0", {WAITLIST: None}, move_on=False)
        # Against itself the release gate would always pass; against the
        # release before it, the name this one dropped is found.
        code, out = strict(repo.path)
        self.assertEqual(code, 1, out)
        self.assertIn("v1.67.0", out)
        self.assertIn(WAITLIST, out)
        repo.git("tag", "-d", "v1.67.0")
        code, out = strict(repo.path)
        self.assertEqual(code, 2, out)  # no earlier release to compare with
        self.assertIn("earlier", out)

    def test_two_release_tags_at_head_use_the_one_below_the_higher(self):
        repo = GitRepo(self)
        repo.release("v1.66.0", {WAITLIST: "x\n"})
        repo.release("v1.67.0", {}, move_on=False)
        repo.tag("v1.67.1")
        code, out = strict(repo.path)
        self.assertEqual(code, 0, out)
        self.assertIn("v1.66.0", out)


class DeltaModeTest(unittest.TestCase):
    """A pull request or a merge group fails only for what it removes."""

    def shipped(self):
        repo = GitRepo(self)
        repo.release("v1.68.0", {WAITLIST: "x\n"})
        return repo

    def test_a_pull_request_that_removes_a_released_name_fails(self):
        repo = self.shipped()
        base, head = repo.pull_request({WAITLIST: None})
        code, out = run(
            repo.path, "--event", "pull_request", "--target", "dev", "--head-sha", head
        )
        self.assertEqual(code, 1, out)
        self.assertIn(WAITLIST, out)

    def test_a_name_dev_already_lacks_is_a_warning_not_a_failure(self):
        repo = GitRepo(self)
        repo.release("v1.68.0", {WAITLIST: "x\n"})
        repo.commit({WAITLIST: None}, "dev lost it earlier")
        base, head = repo.pull_request({"futureagi/accounts/models.py": "x\n"})
        code, out = run(
            repo.path, "--event", "pull_request", "--target", "dev", "--head-sha", head
        )
        self.assertEqual(code, 0, out)
        self.assertIn("warning", out.lower())
        self.assertIn(WAITLIST, out)

    def test_a_pull_request_into_main_is_strict(self):
        repo = GitRepo(self)
        repo.release("v1.68.0", {WAITLIST: "x\n"})
        repo.commit({WAITLIST: None}, "dev lost it earlier")
        base, head = repo.pull_request({"futureagi/accounts/models.py": "x\n"})
        for target, expected in (("dev", 0), ("main", 1), ("feature/x", 0)):
            code, out = run(
                repo.path,
                "--event",
                "pull_request",
                "--target",
                target,
                "--head-sha",
                head,
            )
            self.assertEqual(code, expected, (target, out))

    def test_the_base_is_the_first_parent_not_a_stale_event_base(self):
        # A pull request opened before a back-merge, which then deletes the
        # back-merged file: the event's base sha predates the file, the merge
        # commit's first parent has it.
        repo = GitRepo(self)
        stale = repo.git("rev-parse", "HEAD")
        repo.release("v1.68.0", {WAITLIST: "x\n"})
        base, head = repo.pull_request({WAITLIST: None})
        code, out = run(
            repo.path,
            "--event",
            "pull_request",
            "--target",
            "dev",
            "--head-sha",
            head,
            "--base-sha",
            stale,  # an option this guard does not read
        )
        self.assertEqual(code, 1, out)
        self.assertIn("--base-sha", out)  # ignored, and said so

    def test_a_head_that_is_not_the_pull_requests_test_merge_is_no_verdict(self):
        repo = self.shipped()
        base, head = repo.pull_request({"futureagi/accounts/models.py": "x\n"})
        code, out = run(
            repo.path, "--event", "pull_request", "--target", "dev", "--head-sha", base
        )
        self.assertEqual(code, 2, out)

    def test_a_checkout_without_its_base_is_no_verdict_not_a_pass(self):
        repo = self.shipped()
        repo.pull_request({WAITLIST: None})
        shallow = repo.clone(self, depth=1)
        subprocess.run(
            ["git", "-C", str(shallow), "fetch", "-q", "--depth=1", "--tags", "origin"],
            check=True,
            capture_output=True,
            env={
                **os.environ,
                "GIT_CONFIG_GLOBAL": os.devnull,
                "GIT_CONFIG_NOSYSTEM": "1",
            },
        )
        code, out = run(shallow, "--event", "pull_request", "--target", "dev")
        self.assertEqual(code, 2, out)
        self.assertIn("parent", out)

    def test_a_head_with_one_parent_is_no_verdict(self):
        repo = self.shipped()
        repo.commit({WAITLIST: None})
        code, out = run(repo.path, "--event", "pull_request", "--target", "dev")
        self.assertEqual(code, 2, out)

    def test_a_head_with_three_parents_is_no_verdict(self):
        repo = self.shipped()
        base = repo.git("rev-parse", "HEAD")
        for name in ("a", "b"):
            repo.git("checkout", "-q", "-b", name, base)
            repo.commit({f"futureagi/accounts/{name}.py": "x\n"})
        repo.git("checkout", "-q", "-B", "octo", base)
        repo.commit({}, "own commit, so git keeps the base as a parent")
        repo.git("merge", "-q", "-m", "octopus", "a", "b")
        self.assertEqual(
            len(repo.git("rev-list", "--parents", "-n", "1", "HEAD").split()), 4
        )
        code, out = run(repo.path, "--event", "pull_request", "--target", "dev")
        self.assertEqual(code, 2, out)


class MergeGroupTest(unittest.TestCase):
    GROUP = ("--event", "merge_group", "--target", "dev", "--merge-group-base")

    def test_debt_on_the_base_warns_and_an_entry_that_removes_a_name_fails(self):
        repo = GitRepo(self)
        repo.release("v1.68.0", {WAITLIST: "x\n", WAITLIST_MERGE: "x\n"})
        repo.commit({WAITLIST: None}, "dev lost 0039 earlier")
        base = repo.git("rev-parse", "HEAD")
        repo.commit({WAITLIST_MERGE: None}, "entry removes 0044")
        code, out = run(repo.path, *self.GROUP, base)
        self.assertEqual(code, 1, out)
        self.assertIn(WAITLIST_MERGE, out)
        self.assertIn("warning", out.lower())  # 0039 was already missing
        self.assertIn(WAITLIST, out)

    def test_a_group_that_removes_nothing_passes_over_debt(self):
        repo = GitRepo(self)
        repo.release("v1.68.0", {WAITLIST: "x\n"})
        repo.commit({WAITLIST: None}, "dev lost 0039 earlier")
        base = repo.git("rev-parse", "HEAD")
        repo.commit({"futureagi/accounts/models.py": "x\n"}, "entry")
        code, out = run(repo.path, *self.GROUP, base)
        self.assertEqual(code, 0, out)

    def test_a_base_that_is_not_an_ancestor_or_not_a_commit_is_no_verdict(self):
        repo = GitRepo(self)
        repo.release("v1.68.0", {WAITLIST: "x\n"})
        repo.git("checkout", "-q", "-b", "elsewhere", "HEAD~1")
        other = repo.commit({"futureagi/accounts/other.py": "x\n"})
        repo.git("checkout", "-q", "dev")
        for base in (other, "0" * 40, "not-a-sha", ""):
            code, out = run(
                repo.path,
                "--event",
                "merge_group",
                "--target",
                "dev",
                *(["--merge-group-base", base] if base else []),
            )
            self.assertEqual(code, 2, (base, out))

    def test_a_merge_group_into_main_is_strict(self):
        repo = GitRepo(self)
        repo.release("v1.68.0", {WAITLIST: "x\n"})
        repo.commit({WAITLIST: None}, "main lost it earlier")
        base = repo.git("rev-parse", "HEAD")
        repo.commit({"futureagi/accounts/models.py": "x\n"}, "entry")
        for target, expected in (("dev", 0), ("main", 1)):
            code, out = run(
                repo.path,
                "--event",
                "merge_group",
                "--target",
                target,
                "--merge-group-base",
                base,
            )
            self.assertEqual(code, expected, (target, out))

    def test_a_pull_request_or_group_that_names_no_target_is_strict(self):
        repo = GitRepo(self)
        repo.release("v1.68.0", {WAITLIST: "x\n"})
        repo.commit({WAITLIST: None}, "dev lost it earlier")
        base, head = repo.pull_request({"futureagi/accounts/models.py": "x\n"})
        code, out = run(repo.path, "--event", "pull_request", "--head-sha", head)
        self.assertEqual(code, 1, out)
        code, out = run(repo.path, "--event", "merge_group", "--merge-group-base", base)
        self.assertEqual(code, 1, out)

    def test_the_error_annotation_names_the_failure_not_the_debt(self):
        repo = GitRepo(self)
        repo.release("v1.68.0", {WAITLIST: "x\n", WAITLIST_MERGE: "x\n"})
        repo.commit({WAITLIST: None}, "dev lost 0039 earlier")
        base = repo.git("rev-parse", "HEAD")
        repo.commit({WAITLIST_MERGE: None}, "entry removes 0044")
        with mock.patch.dict(os.environ, {"GITHUB_ACTIONS": "true"}):
            code, out = run(repo.path, *self.GROUP, base)
        self.assertEqual(code, 1, out)
        annotations = [x for x in out.splitlines() if x.startswith("::error")]
        self.assertEqual(len(annotations), 1, out)
        self.assertIn("removed by this change", annotations[0])
        self.assertNotIn("already missing", annotations[0])


class OptionsTest(unittest.TestCase):
    def test_options_this_copy_does_not_know_are_ignored_with_a_warning(self):
        repo = GitRepo(self)
        repo.release("v1.0.0", {})
        code, out = strict(repo.path, "--from-the-future", "x")
        self.assertEqual(code, 0, out)
        self.assertIn("--from-the-future", out)

    def test_an_event_is_required(self):
        repo = GitRepo(self)
        repo.release("v1.0.0", {})
        code, out = run(repo.path)
        self.assertEqual(code, 2, out)


class WorkflowTest(unittest.TestCase):
    """The step in the planning job and the daily step in the update workflow."""

    STEP = "Released migrations stay in the tree"

    def job(self, workflow, name):
        text = (REPO / ".github/workflows" / workflow).read_text()
        start = text.index(f"\n  {name}:\n")
        following = re.search(r"\n  [a-z][a-z0-9-]*:\n", text[start + 1 :])
        return (
            text[start : start + 1 + following.start()] if following else text[start:]
        )

    def step(self, job_text, name):
        start = job_text.index(f"\n      - name: {name}\n")
        following = re.search(r"\n      - ", job_text[start + 1 :])
        end = start + 1 + following.start() if following else len(job_text)
        return job_text[start:end]

    def test_the_planning_job_runs_it_after_the_scope_step_and_splits_dev_push(self):
        changes = self.job("backend-ci.yml", "changes")
        self.assertLess(
            changes.index("Plan from the event base and complete candidate diff"),
            changes.index(f"- name: {self.STEP}"),
        )
        step = self.step(changes, self.STEP)
        self.assertIn(
            "if: ${{ github.event_name != 'push' || github.ref != 'refs/heads/dev' }}",
            step,
        )
        text = (REPO / ".github/workflows/backend-ci.yml").read_text()
        self.assertIn("\n  released-migrations-dev:\n", text)
        self.assertLess(
            text.index("\n  released-migrations-dev:\n"),
            text.index("\n  backend-tests:\n"),
        )
        dev_job = self.job("backend-ci.yml", "released-migrations-dev")
        self.assertIn("name: Released migrations (dev push)", dev_job)
        self.assertIn(
            "if: ${{ !cancelled() && github.event_name == 'push'"
            " && github.ref == 'refs/heads/dev' }}",
            dev_job,
        )
        self.assertIn("fetch-depth: 0", dev_job)
        self.assertIn("persist-credentials: false", dev_job)
        self.assertIn("futureagi/.ci", dev_job)
        self.assertNotIn(
            "released-migrations-dev", self.job("backend-ci.yml", "backend-tests")
        )
        # Nothing depends on released-migrations-dev, so a hotfix migration on
        # main alerts on dev pushes without skipping any downstream test job.
        for name in re.findall(
            r"^  ([a-z][a-z0-9-]*):$", text.split("\njobs:\n", 1)[1], re.MULTILINE
        ):
            if name == "released-migrations-dev":
                continue
            code_only = "\n".join(
                line.split("#", 1)[0]
                for line in self.job("backend-ci.yml", name).splitlines()
            )
            self.assertNotIn("released-migrations-dev", code_only, name)

    def test_the_dev_push_job_is_excluded_from_the_base_health_breaker(self):
        tick = (REPO / ".github/scripts/devflow_tick.py").read_text()
        signals = tick.split("NOT_BASE_SIGNALS = frozenset({", 1)[1].split("})", 1)[0]
        self.assertIn('"Released migrations (dev push)"', signals)
        self.assertIn('"backend / Released migrations (dev push)"', signals)

    def test_the_step_runs_the_base_copy_as_one_isolated_file(self):
        step = self.step(self.job("backend-ci.yml", "changes"), self.STEP)
        self.assertIn('git show "$policy:$file"', step)
        self.assertIn('python3 -I "$copy"', step)
        self.assertNotIn("pull_request.base.sha", step)

    def run_step(self, cwd, job="changes", **env):
        step = self.step(self.job("backend-ci.yml", job), self.STEP)
        script = []
        for line in step.split("\n        run: |\n", 1)[1].splitlines():
            if line.strip() and not line.startswith(" " * 10):
                break
            script.append(line[10:])
        shell = ["bash", "--noprofile", "--norc", "-eo", "pipefail", "-c"]
        with tempfile.TemporaryDirectory() as temp:
            done = subprocess.run(
                [*shell, "\n".join(script) + "\n"],
                cwd=cwd,
                env={
                    **os.environ,
                    "GIT_CONFIG_GLOBAL": os.devnull,
                    "GIT_CONFIG_NOSYSTEM": "1",
                    "RUNNER_TEMP": temp,
                    "GITHUB_REF": "refs/heads/dev",
                    **env,
                },
                capture_output=True,
                text=True,
                timeout=120,
                check=False,
            )
        return done.returncode, done.stdout + done.stderr

    def with_script(self, repo, text=None):
        source = (HERE / "released_migrations.py").read_text()
        return repo.commit(
            {"futureagi/.ci/released_migrations.py": text or source}, "the guard"
        )

    def test_a_push_runs_strict_from_the_checked_out_copy(self):
        incident = Incident(self)
        repo = incident.repo
        self.with_script(repo)
        sha = repo.git("rev-parse", "HEAD")
        code, out = self.run_step(
            repo.path,
            GITHUB_EVENT_NAME="push",
            GITHUB_SHA=sha,
            GITHUB_REF="refs/heads/main",
            BASE_REF="",
        )
        self.assertEqual(code, 1, out)
        self.assertIn(WAITLIST, out)

    def test_the_dev_push_job_runs_strict_and_fails_closed_on_wrong_head(self):
        incident = Incident(self)
        repo = incident.repo
        self.with_script(repo)
        sha = repo.git("rev-parse", "HEAD")
        code, out = self.run_step(
            repo.path,
            job="released-migrations-dev",
            GITHUB_EVENT_NAME="push",
            GITHUB_SHA=sha,
            GITHUB_REF="refs/heads/dev",
        )
        self.assertEqual(code, 1, out)
        self.assertIn(WAITLIST, out)
        code, out = self.run_step(
            repo.path,
            job="released-migrations-dev",
            GITHUB_EVENT_NAME="push",
            GITHUB_SHA="0" * 40,
            GITHUB_REF="refs/heads/dev",
        )
        self.assertNotEqual(code, 0, out)
        clean = GitRepo(self)
        clean.release("v1.68.0", {WAITLIST: "x\n"})
        self.with_script(clean)
        clean_sha = clean.git("rev-parse", "HEAD")
        code, out = self.run_step(
            clean.path,
            job="released-migrations-dev",
            GITHUB_EVENT_NAME="push",
            GITHUB_SHA=clean_sha,
            GITHUB_REF="refs/heads/dev",
        )
        self.assertEqual(code, 0, out)

    def test_a_pull_request_cannot_switch_the_guard_off_by_editing_it(self):
        repo = GitRepo(self)
        repo.release("v1.68.0", {WAITLIST: "x\n"})
        self.with_script(repo)  # the base has the real guard
        base, head = repo.pull_request(
            {
                WAITLIST: None,
                "futureagi/.ci/released_migrations.py": "import sys\nsys.exit(0)\n",
            }
        )
        sha = repo.git("rev-parse", "HEAD")
        code, out = self.run_step(
            repo.path,
            GITHUB_EVENT_NAME="pull_request",
            GITHUB_SHA=sha,
            BASE_REF="dev",
            PR_HEAD=head,
        )
        self.assertEqual(code, 1, out)
        self.assertIn(WAITLIST, out)

    def test_the_pull_request_that_adds_the_guard_runs_its_own_copy(self):
        repo = GitRepo(self)
        repo.release("v1.68.0", {WAITLIST: "x\n"})
        source = (HERE / "released_migrations.py").read_text()
        base, head = repo.pull_request(
            {WAITLIST: None, "futureagi/.ci/released_migrations.py": source}
        )
        sha = repo.git("rev-parse", "HEAD")
        code, out = self.run_step(
            repo.path,
            GITHUB_EVENT_NAME="pull_request",
            GITHUB_SHA=sha,
            BASE_REF="dev",
            PR_HEAD=head,
        )
        self.assertEqual(code, 1, out)
        self.assertIn(WAITLIST, out)

    STUB = "import sys\nsys.stdout.write('CANDIDATE CODE RAN\\n')\nsys.exit(0)\n"

    def queue(self, files=None):
        """The branch as it stands landed, with the guard and a release."""
        repo = GitRepo(self)
        repo.release("v1.68.0", files or {WAITLIST: "x\n", WAITLIST_MERGE: "x\n"})
        return repo

    def land(self, repo, name="dev"):
        landed = repo.git("rev-parse", "HEAD")
        repo.git("update-ref", f"refs/remotes/origin/{name}", landed)
        return landed

    def group(self, repo, sha, base, target="dev"):
        return self.run_step(
            repo.path,
            GITHUB_EVENT_NAME="merge_group",
            GITHUB_SHA=sha,
            MERGE_GROUP_BASE=base,
            BASE_REF=target,
        )

    def test_a_merge_group_runs_delta_from_the_landed_branch(self):
        repo = self.queue()
        repo.commit({WAITLIST: None}, "dev lost 0039 earlier")
        self.with_script(repo)
        base = self.land(repo)
        sha = repo.commit({"futureagi/accounts/models.py": "x\n"}, "entry")
        code, out = self.group(repo, sha, base)
        self.assertEqual(code, 0, out)
        sha = repo.commit({WAITLIST_MERGE: None}, "entry removes 0044")
        code, out = self.group(repo, sha, base)
        self.assertEqual(code, 1, out)

    def test_a_later_queue_entry_does_not_inherit_an_earlier_entrys_deletion(self):
        # Entry 2 is tested on top of entry 1, and GitHub names entry 1's
        # unlanded head as the group's base. Entry 1's deletion is not debt.
        repo = self.queue()
        self.with_script(repo)
        self.land(repo)
        first = repo.commit({WAITLIST: None}, "entry 1 deletes 0039")
        sha = repo.commit({"futureagi/accounts/models.py": "x\n"}, "entry 2")
        code, out = self.group(repo, sha, first)
        self.assertEqual(code, 1, out)
        self.assertIn(WAITLIST, out)

    def test_a_queue_entry_runs_the_landed_guard_not_an_earlier_entrys(self):
        repo = self.queue()
        self.with_script(repo)
        self.land(repo)
        first = repo.commit(
            {"futureagi/.ci/released_migrations.py": self.STUB},
            "entry 1 switches the guard off",
        )
        sha = repo.commit({WAITLIST: None}, "entry 2 deletes 0039")
        code, out = self.group(repo, sha, first)
        self.assertEqual(code, 1, out)
        self.assertNotIn("CANDIDATE CODE RAN", out)

    def test_a_merge_group_into_main_is_strict_in_the_step(self):
        repo = self.queue({WAITLIST: "x\n"})
        repo.commit({WAITLIST: None}, "main lost it earlier")
        self.with_script(repo)
        base = self.land(repo, "main")
        repo.git("update-ref", "refs/remotes/origin/dev", base)
        sha = repo.commit({"futureagi/accounts/models.py": "x\n"}, "entry")
        code, out = self.group(repo, sha, base, "main")
        self.assertEqual(code, 1, out)
        code, out = self.group(repo, sha, base, "dev")
        self.assertEqual(code, 0, out)

    def test_a_merge_group_that_names_no_branch_fails_the_step(self):
        repo = self.queue()
        self.with_script(repo)
        base = self.land(repo)
        sha = repo.commit({"futureagi/accounts/models.py": "x\n"}, "entry")
        code, out = self.group(repo, sha, base, target="")
        self.assertNotEqual(code, 0, out)

    def test_a_checkout_that_is_not_the_event_commit_fails_the_step(self):
        repo = GitRepo(self)
        repo.release("v1.68.0", {})
        self.with_script(repo)
        code, out = self.run_step(
            repo.path, GITHUB_EVENT_NAME="push", GITHUB_SHA="0" * 40, BASE_REF=""
        )
        self.assertNotEqual(code, 0, out)

    def test_a_root_commit_runs_no_candidate_code(self):
        # No parent: the loader must not take the commit itself as the policy.
        repo = GitRepo(
            self,
            files={**BASE_FILES, "futureagi/.ci/released_migrations.py": self.STUB},
        )
        sha = repo.git("rev-parse", "HEAD")
        code, out = self.run_step(
            repo.path,
            GITHUB_EVENT_NAME="pull_request",
            GITHUB_SHA=sha,
            BASE_REF="dev",
            PR_HEAD=sha,
        )
        self.assertNotEqual(code, 0, out)
        self.assertNotIn("CANDIDATE CODE RAN", out)

    def test_a_policy_commit_that_cannot_be_read_runs_no_candidate_code(self):
        repo = GitRepo(
            self,
            files={**BASE_FILES, "futureagi/.ci/released_migrations.py": self.STUB},
        )
        tree = repo.git("rev-parse", "HEAD^{tree}")
        head = repo.git("rev-parse", "HEAD")
        text = (
            f"tree {tree}\nparent {'1' * 40}\nparent {head}\n"
            "author ci <ci@example.invalid> 1 +0000\n"
            "committer ci <ci@example.invalid> 1 +0000\n\nmerge\n"
        )
        done = subprocess.run(
            [
                "git",
                "-C",
                str(repo.path),
                "hash-object",
                "-t",
                "commit",
                "-w",
                "--literally",
                "--stdin",
            ],
            input=text,
            capture_output=True,
            text=True,
            check=True,
            env={
                **os.environ,
                "GIT_CONFIG_GLOBAL": os.devnull,
                "GIT_CONFIG_NOSYSTEM": "1",
            },
        )
        sha = done.stdout.strip()
        repo.git("update-ref", "refs/heads/dev", sha)
        code, out = self.run_step(
            repo.path,
            GITHUB_EVENT_NAME="pull_request",
            GITHUB_SHA=sha,
            BASE_REF="dev",
            PR_HEAD=head,
        )
        self.assertNotEqual(code, 0, out)
        self.assertNotIn("CANDIDATE CODE RAN", out)

    def test_a_pull_request_head_that_is_not_the_second_parent_fails_the_step(self):
        repo = GitRepo(self)
        repo.release("v1.68.0", {WAITLIST: "x\n"})
        self.with_script(repo)
        base, head = repo.pull_request({"futureagi/accounts/models.py": "x\n"})
        sha = repo.git("rev-parse", "HEAD")
        code, out = self.run_step(
            repo.path,
            GITHUB_EVENT_NAME="pull_request",
            GITHUB_SHA=sha,
            BASE_REF="dev",
            PR_HEAD=base,
        )
        self.assertNotEqual(code, 0, out)

    def test_a_prerelease_tag_push_is_compared_below_its_own_version(self):
        repo = GitRepo(self)
        repo.release("v1.64.0", {})
        repo.release("v1.66.0", {WAITLIST: "x\n"})
        repo.git("checkout", "-q", "-b", "maintenance", "v1.64.0")
        repo.commit({}, "cut the prerelease")
        self.with_script(repo)
        sha = repo.git("rev-parse", "HEAD")
        repo.tag("v1.64.1-rc.1")
        code, out = self.run_step(
            repo.path,
            GITHUB_EVENT_NAME="push",
            GITHUB_SHA=sha,
            GITHUB_REF="refs/tags/v1.64.1-rc.1",
            BASE_REF="",
        )
        self.assertEqual(code, 0, out)
        self.assertIn("v1.64.0", out)

    def test_the_daily_step_is_strict_and_runs_only_on_the_schedule(self):
        safety = self.job("update-ci.yml", "safety")
        step = self.step(safety, "Released migrations stay in the tree")
        self.assertIn("if: github.event_name == 'schedule'", step)
        self.assertIn("python3 -I futureagi/.ci/released_migrations.py", step)
        self.assertIn("--event schedule", step)
        # A missing guard script fails the step; it is never a silent pass.
        self.assertNotIn("-f futureagi/.ci/released_migrations.py", step)
        self.assertNotIn("exit 0", step)


if __name__ == "__main__":
    unittest.main()
