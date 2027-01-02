"""The checkout-ee branch resolution, run as written against a local fake EE remote.

The step's bash is read out of .github/actions/checkout-ee/action.yml and run
in a depth-1 clone of a local "EE" repository, as actions/checkout leaves it.
`curl` is a stub that serves recorded pull request listings, so nothing here
reaches the network or needs a token.
"""

import contextlib
import io
import json
import os
import shutil
import stat
import subprocess
import tempfile
import textwrap
import unittest
from pathlib import Path

ACTION = Path(__file__).resolve().parents[1] / "actions/checkout-ee/action.yml"
STEP = "    - name: Resolve the EE branch to test against\n"
POINTER = "release/dev-aaaaaaaaa"
RELEASE_HEAD = "release-please--branches--main"
RELEASE_LINES = ("release/v1.67", "release/v10.0")
NOT_RELEASE_POINTERS = (
    "release/v1.67.0",
    "release/v0.0.0",
    "release/v1",
    "release/v1.67-rc",
    "release/v1.6" + chr(0x667),  # Arabic-Indic digit seven
    "release/vx.y",
)
TOKEN = "SYNTHETIC_DO_NOT_PRINT"
GIT_ENV = {
    "GIT_AUTHOR_NAME": "CI",
    "GIT_AUTHOR_EMAIL": "ci@example.invalid",
    "GIT_COMMITTER_NAME": "CI",
    "GIT_COMMITTER_EMAIL": "ci@example.invalid",
    "GIT_CONFIG_GLOBAL": os.devnull,
    "GIT_CONFIG_NOSYSTEM": "1",
}
FAKE_CURL = """#!/bin/sh
printf '%s\\n' "$@" >> "$FAKE_CURL_LOG"
cat >> "$FAKE_CURL_STDIN"
if [ -n "$FAKE_CURL_FAIL" ]; then
  echo "curl: (22) The requested URL returned error: 403" >&2
  exit 22
fi
cat "$FAKE_PULLS"
"""


def resolution_script():
    """The step's `run: |` block, dedented, exactly as the runner executes it."""
    text = ACTION.read_text()
    step = text[text.index(STEP) :]
    lines = step.split("      run: |\n", 1)[1].splitlines()
    body = []
    for line in lines:
        if line.strip() and not line.startswith("        "):
            break
        body.append(line)
    return textwrap.dedent("\n".join(body)) + "\n"


def git(repo, *args):
    return subprocess.run(
        ["git", "-C", str(repo), *args],
        check=True,
        capture_output=True,
        text=True,
        env={**os.environ, **GIT_ENV},
    ).stdout.strip()


class FakeEE:
    """An EE origin: main (with an older merged release commit), dev, a feature
    branch, its own release-please branch and, optionally, the release pointer
    and release line branches."""

    def __init__(self, root, *, pointer=True, release_lines=()):
        self.origin = root / "ee"
        self.origin.mkdir()
        git(self.origin, "init", "-q", "-b", "main")
        git(self.origin, "config", "uploadpack.allowAnySHA1InWant", "true")
        self.released = self.commit(
            "released"
        )  # what the pointer's pull request merged
        self.main = self.commit("later-on-main")  # main moved on afterwards
        self.branches = {"main": self.main, "released": self.released}
        for name in ("dev", "feature/x", RELEASE_HEAD) + ((POINTER,) if pointer else ()) + tuple(release_lines):
            git(self.origin, "checkout", "-q", "-b", name, self.released)
            self.branches[name] = self.commit(name.replace("/", "-"))
        git(self.origin, "checkout", "-q", "main")

    def commit(self, name):
        (self.origin / "marker").write_text(name)
        git(self.origin, "add", "marker")
        git(self.origin, "commit", "-qm", name)
        return git(self.origin, "rev-parse", "HEAD")


class CheckoutEETests(unittest.TestCase):
    def setUp(self):
        self.root = Path(tempfile.mkdtemp(prefix="checkout-ee-"))
        self.addCleanup(shutil.rmtree, self.root, ignore_errors=True)
        bin_dir = self.root / "bin"
        bin_dir.mkdir()
        curl = bin_dir / "curl"
        curl.write_text(FAKE_CURL)
        curl.chmod(curl.stat().st_mode | stat.S_IEXEC)
        self.bin = bin_dir
        self.curl_log = self.root / "curl.log"
        self.curl_stdin = self.root / "curl.stdin"
        self.pulls_file = self.root / "pulls.json"
        self.script = self.root / "resolve.sh"
        self.script.write_text(resolution_script())

    def run_step(
        self,
        ee,
        branch,
        base,
        pointer="",
        pulls=(),
        curl_fails=False,
        path=None,
        *,
        sha="",
        allow_fallback="true",
        require_sha="false",
        github_output=None,
    ):
        work = self.root / "work"
        if work.exists():
            shutil.rmtree(work)
        git(self.root, "clone", "-q", "--depth=1", ee.origin.as_uri(), str(work))
        self.pulls_file.write_text(json.dumps(list(pulls)))
        env = {
            **os.environ,
            **GIT_ENV,
            "PATH": path or f"{self.bin}{os.pathsep}{os.environ['PATH']}",
            "EE_REPO_BRANCH": branch,
            "EE_BASE_REF": base,
            "EE_RELEASE_POINTER": pointer,
            "EE_INPUT_SHA": sha,
            "EE_ALLOW_FALLBACK": allow_fallback,
            "EE_REQUIRE_SHA": require_sha,
            "EE_API_TOKEN": TOKEN,
            "FAKE_CURL_LOG": str(self.curl_log),
            "FAKE_PULLS": str(self.pulls_file),
            "FAKE_CURL_FAIL": "1" if curl_fails else "",
            "FAKE_CURL_STDIN": str(self.curl_stdin),
        }
        if github_output is not None:
            env["GITHUB_OUTPUT"] = str(github_output)
        result = subprocess.run(
            [
                shutil.which("bash"),
                "--noprofile",
                "--norc",
                "-eo",
                "pipefail",
                str(self.script),
            ],
            cwd=work,
            env=env,
            capture_output=True,
            text=True,
            check=False,
        )
        self.assertNotIn(TOKEN, result.stdout + result.stderr)
        return result, git(work, "rev-parse", "HEAD")

    def curl_calls(self):
        return self.curl_log.read_text() if self.curl_log.exists() else ""

    def pull(self, head=POINTER, base="main", merged=True, sha=None):
        return {
            "head": {"ref": head},
            "base": {"ref": base},
            "merged_at": "2026-12-01T00:00:00Z" if merged else None,
            "merge_commit_sha": sha,
        }

    def test_step_reads_inputs_only_through_its_environment(self):
        script = resolution_script()
        self.assertNotIn("${{", script)
        self.assertIn(
            'for candidate in "${EE_REPO_BRANCH}" "${EE_BASE_REF}" dev main; do', script
        )

    def test_existing_order_for_ordinary_heads_and_queue_targets(self):
        ee = FakeEE(self.root)
        for branch, base, expected in (
            ("feature/x", "dev", "feature/x"),
            ("feature/missing", "dev", "dev"),
            ("feature/missing", "main", "main"),
            ("dev", "dev", "dev"),  # merge group into dev
        ):
            with self.subTest(branch=branch, base=base):
                result, head = self.run_step(ee, branch, base)
                self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
                self.assertEqual(head, ee.branches[expected])
        self.assertEqual(self.curl_calls(), "")

    def test_release_please_name_is_never_a_candidate(self):
        ee = FakeEE(self.root)
        for branch, base in ((RELEASE_HEAD, "dev"), ("feature/missing", RELEASE_HEAD)):
            with self.subTest(branch=branch, base=base):
                result, head = self.run_step(ee, branch, base)
                self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
                self.assertEqual(head, ee.branches["dev"])

    def test_release_please_into_main_without_pointer_fails(self):
        result, _ = self.run_step(FakeEE(self.root), RELEASE_HEAD, "main")
        self.assertNotEqual(result.returncode, 0)
        self.assertIn("needs the release pointer", result.stdout)

    def test_pointer_branch_wins_without_reading_pull_requests(self):
        ee = FakeEE(self.root)
        result, head = self.run_step(ee, RELEASE_HEAD, "main", POINTER)
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assertEqual(head, ee.branches[POINTER])
        self.assertEqual(self.curl_calls(), "")

    def test_release_line_pointer_and_head_are_refused(self):
        ee = FakeEE(self.root, release_lines=RELEASE_LINES)
        for line in RELEASE_LINES:
            with self.subTest(pointer=line):
                result, _ = self.run_step(ee, RELEASE_HEAD, "main", line)
                self.assertNotEqual(result.returncode, 0)
                self.assertIn("Invalid release pointer", result.stdout)
            with self.subTest(branch=line):
                result, _ = self.run_step(ee, line, "dev")
                self.assertNotEqual(result.returncode, 0)
                self.assertIn("cannot pair EE by branch name", result.stdout)
        self.assertEqual(self.curl_calls(), "")

    def test_release_line_base_leaves_line_out_of_chain(self):
        ee = FakeEE(self.root, release_lines=RELEASE_LINES)
        result, head = self.run_step(ee, "feature/missing", "release/v1.67")
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assertEqual(head, ee.branches["dev"])

    def test_release_line_forms_that_are_not_a_release_line_are_refused(self):
        ee = FakeEE(self.root, release_lines=RELEASE_LINES)
        for pointer in NOT_RELEASE_POINTERS:
            with self.subTest(pointer=pointer):
                result, _ = self.run_step(ee, RELEASE_HEAD, "main", pointer)
                self.assertNotEqual(result.returncode, 0)
                self.assertIn("Invalid release pointer", result.stdout)
        self.assertEqual(self.curl_calls(), "")

    def test_deleted_pointer_uses_the_commit_its_merged_pull_request_shipped(self):
        ee = FakeEE(self.root, pointer=False)
        pulls = [
            self.pull(merged=False, sha="c" * 40),  # closed unmerged
            self.pull(head="release/dev-bbbbbbbbb", sha=ee.main),  # another pointer
            self.pull(base="dev", sha=ee.branches["dev"]),
            self.pull(sha=ee.released),
        ]
        result, head = self.run_step(ee, RELEASE_HEAD, "main", POINTER, pulls)
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assertEqual(head, ee.released)  # not main's later tip
        calls = self.curl_calls()
        self.assertIn(
            f"https://api.github.com/repos/future-agi/ee/pulls?state=closed&base=main&head=future-agi:{POINTER}",
            calls,
        )
        # The token reaches curl only on stdin, never in its arguments.
        self.assertNotIn(TOKEN, calls)
        self.assertIn("-H\n@-\n", calls)
        self.assertEqual(
            self.curl_stdin.read_text(), f"Authorization: Bearer {TOKEN}\n"
        )

    def test_missing_jq_fails_closed_before_reading_pull_requests(self):
        ee = FakeEE(self.root, pointer=False)
        # A PATH with only what the step needs besides jq: git, and the fake curl with sh and cat.
        bare = self.root / "bare-bin"
        bare.mkdir()
        for tool in ("git", "sh", "cat"):
            (bare / tool).symlink_to(shutil.which(tool))
        (bare / "curl").symlink_to(self.bin / "curl")
        result, _ = self.run_step(
            ee,
            RELEASE_HEAD,
            "main",
            POINTER,
            [self.pull(sha=ee.released)],
            path=str(bare),
        )
        self.assertNotEqual(result.returncode, 0)
        self.assertIn(
            "jq, which reads EE's pull requests, is not installed", result.stdout
        )
        self.assertEqual(self.curl_calls(), "")

    def test_deleted_pointer_without_exactly_one_merged_pull_request_fails(self):
        ee = FakeEE(self.root, pointer=False)
        for pulls, found in (
            ([], "found 0"),
            ([self.pull(merged=False, sha=ee.released)], "found 0"),
            ([self.pull(sha=ee.released), self.pull(sha=ee.main)], "found 2"),
            ([self.pull(sha=None)], "(null)"),
        ):
            with self.subTest(found=found, pulls=len(pulls)):
                result, _ = self.run_step(ee, RELEASE_HEAD, "main", POINTER, pulls)
                self.assertNotEqual(result.returncode, 0)
                self.assertIn("no single merged pull request", result.stdout)

    def test_unreadable_pull_requests_fail_closed(self):
        result, _ = self.run_step(
            FakeEE(self.root, pointer=False),
            RELEASE_HEAD,
            "main",
            POINTER,
            curl_fails=True,
        )
        self.assertNotEqual(result.returncode, 0)
        self.assertIn("could not be read", result.stdout)

    def test_pointer_is_validated_and_only_accepted_for_a_release_into_main(self):
        ee = FakeEE(self.root)
        for pointer in (
            "release/dev-AAAAAAAAA",
            "release/dev-aaaa",
            "main",
            "release/dev-aaaaaaaaa;x",
        ):
            with self.subTest(pointer=pointer):
                result, _ = self.run_step(ee, RELEASE_HEAD, "main", pointer)
                self.assertNotEqual(result.returncode, 0)
                self.assertIn("Invalid release pointer", result.stdout)
        for branch, base in (("feature/x", "main"), (RELEASE_HEAD, "dev")):
            with self.subTest(branch=branch, base=base):
                result, _ = self.run_step(ee, branch, base, POINTER)
                self.assertNotEqual(result.returncode, 0)
                self.assertIn("applies only", result.stdout)
        self.assertEqual(self.curl_calls(), "")

    def test_release_branch_never_falls_back_to_dev_base_ref(self):
        ee = FakeEE(self.root)
        # Even when base-ref is dev (which exists in EE), a release/* branch
        # with no matching EE branch and no SHA pin must fail closed.
        result, _ = self.run_step(ee, "release/omega-2.0-public", "dev")
        self.assertNotEqual(result.returncode, 0)
        self.assertIn("refusing fallback", result.stdout)

    def test_require_sha_fails_closed_without_pin_even_when_branch_exists(self):
        ee = FakeEE(self.root)
        result, _ = self.run_step(ee, "feature/x", "dev", require_sha="true")
        self.assertNotEqual(result.returncode, 0)
        self.assertIn("Explicit EE SHA pin is required", result.stdout)

    def test_allow_fallback_false_refuses_non_release_fallback_to_dev_or_main(self):
        ee = FakeEE(self.root)
        for base in ("dev", "main"):
            with self.subTest(base=base):
                result, _ = self.run_step(
                    ee, "feature/missing", base, allow_fallback="false"
                )
                self.assertNotEqual(result.returncode, 0)
                self.assertIn("refusing fallback to dev/main", result.stdout)
        # Exact matching non-release branch still resolves when allow-fallback=false.
        result, head = self.run_step(ee, "feature/x", "dev", allow_fallback="false")
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assertEqual(head, ee.branches["feature/x"])

    def test_explicit_sha_pin_resolves_and_missing_or_invalid_sha_fails_closed(self):
        ee = FakeEE(self.root)
        output_file = self.root / "github_output.txt"
        result, head = self.run_step(
            ee,
            "feature/missing",
            "dev",
            sha=ee.released,
            require_sha="true",
            github_output=output_file,
        )
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assertEqual(head, ee.released)
        self.assertEqual(output_file.read_text().strip(), f"resolved-sha={ee.released}")

        # Unfetchable 40-char SHA fails closed with zero fallback to dev/main.
        missing_sha = "f" * 40
        result, _ = self.run_step(ee, "feature/x", "dev", sha=missing_sha)
        self.assertNotEqual(result.returncode, 0)
        self.assertIn("refusing to fall back to dev/main", result.stdout)

        # Malformed SHA pin fails closed before touching git.
        result, _ = self.run_step(ee, "feature/x", "dev", sha="not-a-sha")
        self.assertNotEqual(result.returncode, 0)
        self.assertIn("Invalid EE SHA pin", result.stdout)

        # Abbreviated SHA pin fails closed: `git fetch --depth=1 origin <abbrev>`
        # cannot resolve it, so require the full 40-character SHA up front.
        result, _ = self.run_step(ee, "feature/x", "dev", sha=ee.released[:12])
        self.assertNotEqual(result.returncode, 0)
        self.assertIn("Invalid EE SHA pin", result.stdout)
        self.assertIn("full 40-character", result.stdout)

    def test_release_base_ref_never_falls_back_to_dev_or_main(self):
        ee = FakeEE(self.root)
        result, _ = self.run_step(ee, "feature/missing", "release/omega-2.0-public")
        self.assertNotEqual(result.returncode, 0)
        self.assertIn("refusing fallback to dev/main", result.stdout)


if __name__ == "__main__":
    with contextlib.redirect_stdout(io.StringIO()):
        unittest.main()
