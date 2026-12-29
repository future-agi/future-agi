"""Offline checks for the newcomer docs: they point at this repository's Discussions, not the
near-empty organisation page, and the link-check workflow covers them.

    python3 -I .github/scripts/test_docs_links.py -v
"""

import os
import re
import unittest

ROOT = os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
DOCS = ("README.md", "CONTRIBUTING.md", "CONTRIBUTION_POLICY.md", ".github/ISSUE_TEMPLATE/config.yml")
REPO_DISCUSSIONS = "https://github.com/future-agi/future-agi/discussions"
WORKFLOW = ".github/workflows/docs-link-check.yml"


def read(path):
    with open(os.path.join(ROOT, path), encoding="utf-8") as handle:
        return handle.read()


class DiscussionsLinks(unittest.TestCase):
    def test_no_org_discussions_links(self):
        for path in DOCS:
            with self.subTest(path=path):
                self.assertNotRegex(read(path), r"github\.com/orgs/future-agi/discussions")

    def test_readme_links_repo_discussions(self):
        self.assertIn(f"]({REPO_DISCUSSIONS})", read("README.md"))

    def test_issue_chooser_links_repo_discussions(self):
        self.assertIn(f"url: {REPO_DISCUSSIONS}", read(".github/ISSUE_TEMPLATE/config.yml"))


class PickupPolicy(unittest.TestCase):
    def test_contributing_names_the_unclaimed_search(self):
        text = read("CONTRIBUTING.md")
        self.assertIn("is:issue is:open label:accepted no:assignee -label:in-flight -linked:pr", text)
        self.assertIn("label%3Aaccepted+no%3Aassignee+-label%3Ain-flight+-linked%3Apr", text)
        self.assertIn("no activity for 30 days", text)
        self.assertIn("**3 business days**", text)


class LinkCheckWorkflow(unittest.TestCase):
    def setUp(self):
        self.workflow = read(WORKFLOW)

    def test_covers_the_newcomer_docs(self):
        for path in ("README.md", "CONTRIBUTING.md", "CONTRIBUTION_POLICY.md", ".github/**/*.md"):
            with self.subTest(path=path):
                self.assertIn(f'"{path}"', self.workflow)  # pull_request paths
                self.assertRegex(self.workflow, rf"\n\s+'?(\./)?{re.escape(path)}'?\n")  # lychee inputs

    def test_runs_on_schedule_and_dispatch_read_only(self):
        self.assertIn("schedule:", self.workflow)
        self.assertIn("workflow_dispatch:", self.workflow)
        self.assertRegex(self.workflow, r"permissions:\n\s+contents: read\n")

    def test_actions_pinned_to_full_sha(self):
        uses = re.findall(r"uses:\s*(\S+)", self.workflow)
        self.assertTrue(any(u.startswith("lycheeverse/lychee-action@") for u in uses))
        for use in uses:
            with self.subTest(use=use):
                self.assertRegex(use, r"@[0-9a-f]{40}$")

    def test_config_accepts_429(self):
        self.assertRegex(read("lychee.toml"), r'accept = \[[^\]]*"429"')


if __name__ == "__main__":
    unittest.main()
