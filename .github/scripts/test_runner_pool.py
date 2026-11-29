"""Tests for runner_pool.py: the merge-queue runner pool keeps check names, labels and secrets."""

import json
import sys
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
import runner_pool  # noqa: E402

BASE = """name: ci
on: [pull_request, merge_group]
jobs:
  test:
    name: Backend shard
    runs-on: ubuntu-24.04
    permissions:
      contents: read
    steps:
      - run: echo ${{ secrets.TOKEN_A }}
  pass:
    name: Backend Tests Pass
    runs-on: ubuntu-latest
    steps:
      - run: true
"""
POOLED = BASE.replace(
    "runs-on: ubuntu-24.04",
    "runs-on: ${{ github.event_name == 'merge_group' && 'blacksmith-4vcpu-ubuntu-2404' || 'ubuntu-24.04' }}",
).replace(
    "runs-on: ubuntu-latest",
    "runs-on: ${{ github.event_name == 'merge_group' && 'blacksmith-2vcpu-ubuntu-2404' || 'ubuntu-latest' }}",
)


def inventory_of(text):
    return {wf: runner_pool.snapshot({wf: text})[wf] for wf in runner_pool.WORKFLOWS}


def texts_of(text):
    return {wf: text for wf in runner_pool.WORKFLOWS}


class RunnerPool(unittest.TestCase):
    def test_pooled_runs_on_matches_unpooled_inventory(self):
        self.assertEqual(runner_pool.check(texts_of(POOLED), inventory_of(BASE)), [])

    def test_renamed_required_check_fails(self):
        renamed = POOLED.replace("Backend Tests Pass", "Backend Tests Passed")
        self.assertTrue(any("name" in e for e in runner_pool.check(texts_of(renamed), inventory_of(BASE))))

    def test_removed_job_fails(self):
        removed = POOLED.split("  pass:")[0]
        self.assertTrue(any("job ids changed" in e for e in runner_pool.check(texts_of(removed), inventory_of(BASE))))

    def test_pool_on_every_event_fails(self):
        always = BASE.replace("runs-on: ubuntu-24.04", "runs-on: blacksmith-4vcpu-ubuntu-2404")
        self.assertTrue(runner_pool.check(texts_of(always), inventory_of(BASE)))

    def test_fallback_label_change_fails(self):
        swapped = POOLED.replace("|| 'ubuntu-24.04'", "|| 'ubuntu-latest'")
        self.assertTrue(any("github_runs_on" in e for e in runner_pool.check(texts_of(swapped), inventory_of(BASE))))

    def test_unknown_pool_label_fails(self):
        odd = POOLED.replace("blacksmith-4vcpu-ubuntu-2404", "some-other-runner")
        self.assertTrue(runner_pool.check(texts_of(odd), inventory_of(BASE)))

    def test_new_secret_fails(self):
        leaky = POOLED.replace("echo ${{ secrets.TOKEN_A }}", "echo ${{ secrets.TOKEN_A }} ${{ secrets.TOKEN_B }}")
        self.assertTrue(any("secrets" in e for e in runner_pool.check(texts_of(leaky), inventory_of(BASE))))

    def test_forwarding_secrets_to_reusable_workflow_fails(self):
        caller = POOLED.replace("jobs:\n", "jobs:\n  backend:\n    uses: ./.github/workflows/backend-ci.yml\n    secrets: inherit\n", 1)
        plain = POOLED.replace("jobs:\n", "jobs:\n  backend:\n    uses: ./.github/workflows/backend-ci.yml\n", 1)
        self.assertEqual(runner_pool.check(texts_of(plain), inventory_of(plain)), [])
        self.assertTrue(any("forward secrets" in e for e in runner_pool.check(texts_of(caller), inventory_of(plain))))

    def test_permissions_change_fails(self):
        wider = POOLED.replace("      contents: read", "      contents: write")
        self.assertTrue(any("permissions" in e for e in runner_pool.check(texts_of(wider), inventory_of(BASE))))

    def test_repository_workflows_match_inventory(self):
        inventory = json.loads(runner_pool.INVENTORY.read_text())
        self.assertEqual(runner_pool.check(runner_pool.load_texts(), inventory), [])
        names = {job["name"] for wf in inventory.values() for job in wf.values()}
        self.assertIn("Backend Tests Pass", names)
        self.assertIn("E2E Tests Pass", names)


if __name__ == "__main__":
    unittest.main()
