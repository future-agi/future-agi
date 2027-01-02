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
        fixture = Fixture(self.root)
        commit_a = commit(fixture.origin, "ordinary-a")
        for number, (event, head, base, ref, target) in enumerate((
            ("pull_request", "feature/x", "main", "", commit_a),
            ("pull_request", "feature/x", "dev", "", commit_a),
            ("pull_request", HEAD, "dev", "", commit_a),
            ("pull_request", "feature/x", "release/v1.67", "", commit_a),
            ("merge_group", "", "dev", "refs/heads/gh-readonly-queue/dev/pr-1-aaaa", fixture.tip),
            ("push", "", "", "refs/heads/dev", fixture.tip),
            ("workflow_dispatch", HEAD, "", "", commit_a),
            ("pull_request_target", HEAD, "main", "", commit_a),
            ("pull_request", "release/v1.67.0", "main", "", commit_a),
        )):
            with self.subTest(case=number, event=event, head=head, base=base):
                derived = pointer.derive(
                    fixture.origin, event, head, base, target,
                    ref=ref, head_sha=target if event == "pull_request" else "", fetch=False,
                )
                self.assertEqual(derived, "")

    def test_a_release_line_into_any_base_is_refused_before_any_lookup(self):
        missing = self.root / "not-a-repository"  # never read: the refusal comes before any git call
        for head in ("release/v1.67", "release/v10.0"):
            for base in ("main", "dev", "feature/other", "release/v1.66", ""):
                with self.subTest(head=head, base=base):
                    expected = (
                        f"{head.replace('.', '[.]')} into main pairs its satellites only at"
                        if base == "main"
                        else f"{head.replace('.', '[.]')} is a release line; pairing its satellites by branch name is refused"
                    )
                    with self.assertRaisesRegex(pointer.PointerError, expected):
                        pointer.derive(missing, "pull_request", head, base, "a" * 40)

    def test_manual_and_push_on_release_line_or_release_tag_are_refused(self):
        missing = self.root / "not-a-repository"
        for event, head, ref, ref_name in (
            ("workflow_dispatch", "release/v1.67", "refs/heads/release/v1.67", "release/v1.67"),
            ("pull_request_target", "release/v1.67", "", "release/v1.67"),
            ("push", "", "refs/heads/release/v10.0", "release/v10.0"),
            ("workflow_dispatch", "", "refs/tags/v1.67.0", "v1.67.0"),
            ("workflow_dispatch", "", "refs/tags/v1.67.0-rc.1", "v1.67.0-rc.1"),
            ("workflow_dispatch", "", "refs/tags/v1.67", "v1.67"),
            ("workflow_dispatch", "", "refs/tags/release/v1.67", "release/v1.67"),
            ("workflow_dispatch", "v1.67.0", "", "v1.67.0"),
            ("push", "", "refs/tags/v1.68.0", "v1.68.0"),
            ("push", "", "refs/tags/v1.68.0-rc.1", "v1.68.0-rc.1"),
        ):
            with self.subTest(event=event, head=head, ref=ref), \
                    self.assertRaisesRegex(pointer.PointerError, "cannot pair its satellites"):
                pointer.derive(missing, event, head, "", "a" * 40, ref=ref, ref_name=ref_name)

        # Non-release tags are not blocked.
        fixture = Fixture(self.root)
        tip = commit(fixture.origin, "tag-check")
        self.assertEqual(
            pointer.derive(
                fixture.origin, "workflow_dispatch", "", "", tip,
                ref="refs/tags/docs-preview", ref_name="docs-preview", fetch=False,
            ),
            "",
        )

    def test_other_branch_pointing_at_release_line_commit_is_refused(self):
        fixture = Fixture(self.root)
        git(fixture.origin, "checkout", "-q", "-b", "release/v1.67", fixture.released)
        line_tip = commit(fixture.origin, "release-line-tip")
        git(fixture.origin, "checkout", "-q", "-b", "alias-branch", line_tip)
        pr_merge = merge(fixture.origin, fixture.released, line_tip, "Merge alias")

        # Pull request from alias branch via PR_HEAD_SHA
        with self.assertRaisesRegex(pointer.PointerError, "points at release line release/v1\\.67"):
            pointer.derive(
                fixture.origin, "pull_request", "alias-branch", "dev", fixture.tested,
                head_sha=line_tip, fetch=False,
            )
        # Pull request from alias branch via merge commit's second parent
        with self.assertRaisesRegex(pointer.PointerError, "points at release line release/v1\\.67"):
            pointer.derive(
                fixture.origin, "pull_request", "alias-branch", "main", pr_merge,
                fetch=False,
            )
        # Manual run on alias branch pointing at release/v1.67's tip
        with self.assertRaisesRegex(pointer.PointerError, "points at release line release/v1\\.67"):
            pointer.derive(
                fixture.origin, "workflow_dispatch", "", "", line_tip,
                ref="refs/heads/alias-branch", ref_name="alias-branch", fetch=False,
            )
        # Clone with remote origin exercises ls-remote against the local origin repo.
        clone = self.root / "clone-ls-remote"
        git(self.root, "clone", "-q", "--depth=1", fixture.origin.as_uri(), str(clone))
        with self.assertRaisesRegex(pointer.PointerError, "points at release line release/v1\\.67"):
            pointer.derive(
                clone, "workflow_dispatch", "", "", line_tip,
                ref="refs/heads/alias-branch", ref_name="alias-branch", fetch=True,
            )
        # Trunk pushes on dev/main remain allowed even if a release line was freshly cut at the same commit.
        self.assertEqual(
            pointer.derive(
                fixture.origin, "push", "", "", line_tip,
                ref="refs/heads/dev", ref_name="dev", fetch=False,
            ),
            "",
        )

    def test_release_certification_on_a_release_tag_keeps_the_existing_pairing(self):
        # release-images.yml calls Backend CI at the tag it publishes; that run
        # must still pass, including when the tag sits on a release line's tip.
        fixture = Fixture(self.root)
        git(fixture.origin, "checkout", "-q", "-b", "release/v1.68", fixture.released)
        line_tip = commit(fixture.origin, "release-line-tip")
        for event in ("push", "workflow_dispatch"):
            for tag in ("v1.68.0", "v1.68.1-rc.2", "v1.68.0-beta.1"):
                with self.subTest(event=event, tag=tag):
                    self.assertEqual(
                        pointer.derive(
                            fixture.origin, event, "", "", line_tip,
                            ref=f"refs/tags/{tag}", ref_name=tag, fetch=False, release_gate=True,
                        ),
                        "",
                    )
                    # Without the release certification mark the same run is refused.
                    with self.assertRaisesRegex(pointer.PointerError, f"Release-named tag {tag.replace('.', '[.]')}"):
                        pointer.derive(
                            fixture.origin, event, "", "", line_tip,
                            ref=f"refs/tags/{tag}", ref_name=tag, fetch=False,
                        )

    def test_release_certification_mark_never_admits_a_release_line(self):
        missing = self.root / "not-a-repository"
        for event, head, ref, ref_name, expected in (
            ("push", "", "refs/heads/release/v1.68", "release/v1.68", "Release line release/v1[.]68"),
            ("workflow_dispatch", "", "refs/heads/release/v1.68", "release/v1.68", "Release line release/v1[.]68"),
            ("push", "", "refs/tags/release/v1.68", "release/v1.68", "Release-named tag release/v1[.]68"),
            ("push", "", "refs/tags/v1.68", "v1.68", "Release-named tag v1[.]68"),
            ("pull_request", "release/v1.68", "", "", "release/v1[.]68 is a release line"),
            ("pull_request_target", "", "refs/tags/v1.68.0", "v1.68.0", "Release-named tag v1[.]68[.]0"),
        ):
            with self.subTest(event=event, head=head, ref=ref), self.assertRaisesRegex(pointer.PointerError, expected):
                pointer.derive(
                    missing, event, head, "dev", "a" * 40,
                    ref=ref, ref_name=ref_name, release_gate=True,
                )

    def test_composite_action_and_workflow_changes_gates_exist(self):
        repo_root = Path(__file__).resolve().parents[2]
        action = (repo_root / ".github/actions/release-pointer/action.yml").read_text(encoding="utf-8")
        self.assertIn('python3 -I "$GITHUB_ACTION_PATH/release-pointer.py"', action)
        self.assertIn("outputs:", action)
        self.assertIn("pointer:", action)
        for wf in ("backend-ci.yml", "e2e-ci.yml", "api-contracts.yml"):
            text = (repo_root / ".github/workflows" / wf).read_text(encoding="utf-8")
            self.assertIn("Refuse release-line pairing by name", text, wf)
        self.assertIn("release-gate:", action)
        backend = (repo_root / ".github/workflows/backend-ci.yml").read_text(encoding="utf-8")
        self.assertIn(
            "RELEASE_GATE: ${{ github.workflow == 'release-images' && inputs.scope == 'full' "
            "&& startsWith(github.ref, 'refs/tags/v') && 'true' || 'false' }}",
            backend,
        )
        release = (repo_root / ".github/workflows/release-images.yml").read_text(encoding="utf-8")
        self.assertIn("\nname: release-images\n", release)
        self.assertIn("uses: ./.github/workflows/backend-ci.yml\n    with:\n      scope: full\n", release)


class MainTests(unittest.TestCase):
    def run_main(self, env):
        root = Path(tempfile.mkdtemp(prefix="release-pointer-main-"))
        self.addCleanup(shutil.rmtree, root, ignore_errors=True)
        fixture = Fixture(root)
        head_sha = commit(fixture.origin, "ordinary-main")
        out = root / "github.out"
        out.write_text("", encoding="utf-8")
        # The runner's own ref and gate mark never reach a case: this file also
        # runs in the release gate, whose ref is a release tag.
        ambient = {"GITHUB_REF": "", "GITHUB_REF_NAME": "", "RELEASE_GATE": "false"}
        with patch.dict(
            os.environ,
            {**ambient, **env, "GITHUB_OUTPUT": str(out), "PR_HEAD_SHA": env.get("PR_HEAD_SHA", head_sha)},
            clear=False,
        ), patch.object(pointer.Path, "cwd", return_value=fixture.origin), \
                contextlib.redirect_stdout(io.StringIO()) as stdout:
            code = pointer.main()
            return code, out.read_text(encoding="utf-8"), stdout.getvalue()

    def test_ordinary_pull_request_writes_an_empty_pointer(self):
        code, output, _ = self.run_main(
            {"GITHUB_EVENT_NAME": "pull_request", "HEAD": "fix/x", "BASE": "dev", "GITHUB_SHA": "a" * 40}
        )
        self.assertEqual((code, output), (0, "pointer=\n"))

    def test_release_certification_tag_run_writes_an_empty_pointer(self):
        tag_run = {
            "GITHUB_EVENT_NAME": "push", "HEAD": "", "BASE": "", "GITHUB_SHA": "a" * 40,
            "GITHUB_REF": "refs/tags/v1.68.0", "GITHUB_REF_NAME": "v1.68.0", "PR_HEAD_SHA": "",
        }
        code, output, _ = self.run_main({**tag_run, "RELEASE_GATE": "true"})
        self.assertEqual((code, output), (0, "pointer=\n"))
        code, output, stdout = self.run_main({**tag_run, "RELEASE_GATE": "false"})
        self.assertEqual((code, output), (1, ""))
        self.assertIn("::error::Release-named tag v1.68.0", stdout)

    def test_failure_is_an_error_and_writes_nothing(self):
        code, output, stdout = self.run_main(
            {"GITHUB_EVENT_NAME": "pull_request", "HEAD": HEAD, "BASE": "main", "GITHUB_SHA": ""}
        )
        self.assertEqual((code, output), (1, ""))
        self.assertIn("::error::", stdout)

    def test_derive_git_fetch_clears_saved_github_extraheader(self):
        root = Path(tempfile.mkdtemp(prefix="release-pointer-fetch-"))
        self.addCleanup(shutil.rmtree, root, ignore_errors=True)
        fixture = Fixture(root)
        clone = fixture.shallow_clone(root)
        seen_cmds: list[list[str]] = []
        real_run = subprocess.run

        def record_run(cmd, *args, **kwargs):
            seen_cmds.append(list(cmd))
            return real_run(cmd, *args, **kwargs)

        with patch.object(pointer.subprocess, "run", side_effect=record_run):
            derived = pointer.derive(
                clone, "pull_request", HEAD, "main", fixture.tested, fetch=True
            )
        self.assertEqual(derived, f"release/dev-{fixture.released[:9]}")
        fetch_cmds = [cmd for cmd in seen_cmds if "fetch" in cmd]
        self.assertTrue(fetch_cmds)
        for cmd in fetch_cmds:
            idx = cmd.index("fetch")
            self.assertEqual(
                cmd[idx - 2 : idx],
                ["-c", "http.https://github.com/.extraheader="],
            )

    def test_refuse_release_line_quotes_caps_base_and_escapes_error_line(self):
        raw_base = ("feature/" + "x" * 200) + "\n::add-mask::injected"
        code, output, stdout = self.run_main(
            {
                "GITHUB_EVENT_NAME": "pull_request",
                "HEAD": "release/v1.68",
                "BASE": raw_base,
                "GITHUB_SHA": "a" * 40,
            }
        )
        self.assertEqual((code, output), (1, ""))
        lines = [line for line in stdout.splitlines() if line.strip()]
        self.assertEqual(len(lines), 1)
        self.assertTrue(lines[0].startswith("::error::"))
        self.assertNotIn("::add-mask::", lines[0])
        self.assertIn("target base 'feature/", lines[0])
        self.assertIn("...'", lines[0])


if __name__ == "__main__":
    with contextlib.redirect_stdout(io.StringIO()):
        unittest.main()
