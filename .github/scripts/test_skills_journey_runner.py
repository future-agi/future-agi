"""Tests for Skills registered journeys runner gating on merge groups."""

from __future__ import annotations

import pathlib
import re
import unittest

ROOT = pathlib.Path(__file__).resolve().parents[2]
E2E_CI = ROOT / ".github" / "workflows" / "e2e-ci.yml"
BACKEND_CI = ROOT / ".github" / "workflows" / "backend-ci.yml"
JOURNEYS = ROOT / ".github" / "workflows" / "skills-e2e-journeys.yml"

EXPECTED_ALLOW_INPUT = (
    "${{ github.event_name != 'merge_group' || needs.queue-forks.outputs.forks == 'false' }}"
)
EXPECTED_CONDITION = (
    "vars.SKILLS_JOURNEY_RUNNER == 'blacksmith' && inputs.allow_blacksmith"
)
EXPECTED_RUNS_ON = (
    f"${{{{ ({EXPECTED_CONDITION}) && 'blacksmith-8vcpu-ubuntu-2404' || 'ubuntu-24.04' }}}}"
)
EXPECTED_ENV = (
    f"${{{{ ({EXPECTED_CONDITION}) && 'blacksmith' || 'github' }}}}"
)


def _job_block(text: str, job_id: str) -> str:
    match = re.search(
        rf"(?m)^  {re.escape(job_id)}:\r?\n(?:^(?:    .*|\s*)\r?\n)*",
        text,
    )
    if not match:
        raise AssertionError(f"job {job_id!r} not found")
    return match.group(0)


def _step_block(job_text: str, marker: str) -> str:
    parts = re.split(r"(?m)^      - ", job_text)
    for part in parts[1:]:
        if marker in part:
            return part
    raise AssertionError(f"step containing {marker!r} not found")


class SkillsJourneyRunnerTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls) -> None:
        cls.e2e_text = E2E_CI.read_text(encoding="utf-8")
        cls.backend_text = BACKEND_CI.read_text(encoding="utf-8")
        cls.journeys_text = JOURNEYS.read_text(encoding="utf-8")

    def test_e2e_ci_gates_skills_journeys_via_queue_forks(self) -> None:
        job = _job_block(self.e2e_text, "skills-journeys")
        self.assertRegex(job, r"(?m)^    needs: \[changes, skill-packages, queue-forks\]\r?$")
        if_match = re.search(
            r"(?m)^    if: >-\r?\n((?:^      [^\r\n]+\r?\n)+)",
            job,
        )
        self.assertIsNotNone(if_match, "skills-journeys multi-line if condition missing")
        condition = " ".join(line.strip() for line in if_match.group(1).splitlines())
        self.assertTrue(
            condition.startswith("${{ !cancelled()"),
            f"skills-journeys condition must start with !cancelled(): {condition}",
        )
        self.assertNotIn("queue-forks", condition)
        self.assertRegex(job, r"(?ms)^    permissions:\r?\n      contents: read\r?$")
        self.assertNotRegex(job, r"(?m)^    secrets:")
        self.assertIn(f"allow_blacksmith: {EXPECTED_ALLOW_INPUT}", job)

    def test_worker_fails_closed_and_shares_one_runner_condition(self) -> None:
        self.assertRegex(
            self.journeys_text,
            r"(?m)^      allow_blacksmith: \{required: false, type: boolean, default: false\}\r?$",
        )
        worker = _job_block(self.journeys_text, "worker")
        self.assertRegex(worker, r"(?ms)^    permissions:\r?\n      contents: read\r?$")
        self.assertNotRegex(worker, r"(?m)^    secrets:")
        self.assertIn(f"    runs-on: {EXPECTED_RUNS_ON}", worker)
        self.assertEqual(worker.count(f"RUNNER_LABEL: {EXPECTED_RUNS_ON}"), 2)
        self.assertEqual(worker.count(f"JOURNEY_ENVIRONMENT: {EXPECTED_ENV}"), 2)

        collect = _step_block(worker, "id: collect")
        self.assertIn(f"RUNNER_LABEL: {EXPECTED_RUNS_ON}", collect)
        self.assertIn(f"JOURNEY_ENVIRONMENT: {EXPECTED_ENV}", collect)

    def test_fallback_reason_written_to_step_summary(self) -> None:
        worker = _job_block(self.journeys_text, "worker")
        fallback = _step_block(worker, "name: Note runner fallback in summary")
        self.assertIn(
            "if: ${{ vars.SKILLS_JOURNEY_RUNNER == 'blacksmith' && !inputs.allow_blacksmith }}",
            fallback,
        )
        self.assertIn('>> "$GITHUB_STEP_SUMMARY"', fallback)
        self.assertIn("::notice title=Skills journey runner fallback::", fallback)

    def test_this_file_runs_in_policy_self_test(self) -> None:
        job = _job_block(self.backend_text, "policy-self-test")
        self.assertIn(
            "run: python3 -I .github/scripts/test_skills_journey_runner.py",
            job,
        )


if __name__ == "__main__":
    unittest.main(verbosity=2)
