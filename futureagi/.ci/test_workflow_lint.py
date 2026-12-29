"""Pins for .github/workflows/workflow-lint.yml.

The workflow gives every workflow diff its actionlint and shellcheck output at
the exact head (gilfoyle's review rule). These tests keep it pinned, read-only
and limited to pull requests that change workflow or action files.
"""

import pathlib
import re
import unittest

ROOT = pathlib.Path(__file__).resolve().parents[2]
WORKFLOW = (ROOT / ".github/workflows/workflow-lint.yml").read_text(encoding="utf-8")


class WorkflowLintTest(unittest.TestCase):
    def test_runs_only_on_pull_requests_that_change_workflows_or_actions(self):
        on = WORKFLOW.split("\non:\n", 1)[1].split("\npermissions:", 1)[0]
        self.assertEqual(re.findall(r"^  (\w+):", on, re.M), ["pull_request"])
        self.assertIn("types: [opened, synchronize, reopened]", on)
        paths = re.findall(r'^      - "([^"]+)"$', on, re.M)
        self.assertEqual(
            paths,
            [".github/workflows/**", ".github/actions/**.sh", ".github/scripts/**.sh"],
        )

    def test_is_read_only_and_uses_no_secrets(self):
        self.assertIn("\npermissions:\n  contents: read\n", WORKFLOW)
        self.assertNotIn("secrets.", WORKFLOW)
        self.assertIn("persist-credentials: false", WORKFLOW)

    def test_tools_are_pinned_by_version_and_sha256(self):
        self.assertIn('ACTIONLINT_VERSION: "1.7.7"', WORKFLOW)
        self.assertIn('SHELLCHECK_VERSION: "0.10.0"', WORKFLOW)
        for name in ("ACTIONLINT_SHA256", "SHELLCHECK_SHA256"):
            match = re.search(rf'{name}: "([0-9a-f]+)"', WORKFLOW)
            self.assertIsNotNone(match, name)
            self.assertEqual(len(match.group(1)), 64, name)
        self.assertEqual(WORKFLOW.count("sha256sum --check --strict -"), 2)
        # Every action is pinned to a full commit SHA, like the binaries.
        uses = re.findall(r"uses: (\S+)", WORKFLOW)
        self.assertTrue(uses)
        for ref in uses:
            self.assertRegex(ref, r"^[\w.-]+/[\w.-]+@[0-9a-f]{40}$")

    def test_lints_the_exact_head_and_reports_without_failing(self):
        self.assertIn("ref: ${{ github.event.pull_request.head.sha }}", WORKFLOW)
        self.assertIn('>> "$GITHUB_STEP_SUMMARY"', WORKFLOW)
        # Report-only: existing alias findings in other workflows must not fail
        # every workflow PR. The step runs without -e, and each tool call ends
        # in `|| true`, so no finding or tool exit status fails the job.
        lint = WORKFLOW.split("- name: Lint the changed files", 1)[1]
        self.assertIn("shell: bash --noprofile --norc -uo pipefail {0}", lint)
        self.assertNotIn("exit 1", lint)
        self.assertIn('actionlint -no-color -oneline "$2") 2>&1 || true', lint)
        self.assertIn('shellcheck -f gcc "$2") 2>&1 || true', lint)

    def test_no_comment_reads_as_a_shellcheck_directive(self):
        # ShellCheck parses a comment starting with "shellcheck" as a directive;
        # a malformed one (SC1073) stops it checking the rest of the script.
        # Real directives (`# shellcheck disable=SC2086`) stay allowed.
        prose = re.compile(r"^\s*#\s*shellcheck\b(?!\s+\w+=).*$", re.M)
        self.assertEqual(prose.findall(WORKFLOW), [])
        self.assertIsNone(prose.search("  # shellcheck disable=SC2086"))
        self.assertIsNotNone(prose.search("  # shellcheck findings in run: blocks"))

    def test_pr_controlled_paths_never_reach_a_sed_script(self):
        lint = WORKFLOW.split("- name: Lint the changed files", 1)[1]
        self.assertIn("git diff -z --name-status -M", lint)
        self.assertNotRegex(lint, r"sed [^\n]*\$path")
        self.assertIn('printf \'%s: %s\\n\' "$path" "$line"', lint)


if __name__ == "__main__":
    unittest.main()
