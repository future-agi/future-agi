"""Tests for Skills registered journeys runner gating on merge groups."""

from __future__ import annotations

import pathlib
import re
import unittest

import yaml

ROOT = pathlib.Path(__file__).resolve().parents[2]
E2E_CI = ROOT / ".github" / "workflows" / "e2e-ci.yml"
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


def _eval_allow_blacksmith(event_name: str, forks_output: str) -> bool:
    return event_name != "merge_group" or forks_output == "false"


def _eval_runner(
    journey_runner_var: str, allow_blacksmith: bool
) -> tuple[str, str]:
    paid = journey_runner_var.lower() == "blacksmith" and allow_blacksmith
    return (
        "blacksmith-8vcpu-ubuntu-2404" if paid else "ubuntu-24.04",
        "blacksmith" if paid else "github",
    )


class SkillsJourneyRunnerTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls) -> None:
        cls.e2e = yaml.safe_load(E2E_CI.read_text(encoding="utf-8"))
        cls.journeys = yaml.safe_load(JOURNEYS.read_text(encoding="utf-8"))

    def test_e2e_ci_gates_skills_journeys_via_queue_forks(self) -> None:
        job = self.e2e["jobs"]["skills-journeys"]
        self.assertEqual(job["needs"], ["changes", "skill-packages", "queue-forks"])
        condition = str(job["if"])
        self.assertTrue(
            re.match(r"^\$\{\{\s*!cancelled\(\)", condition),
            f"skills-journeys condition must start with !cancelled(): {condition}",
        )
        self.assertNotIn("queue-forks", condition)
        self.assertEqual(job["permissions"], {"contents": "read"})
        self.assertNotIn("secrets", job)
        self.assertEqual(job["with"]["allow_blacksmith"], EXPECTED_ALLOW_INPUT)

    def test_worker_fails_closed_and_shares_one_runner_condition(self) -> None:
        on_section = self.journeys.get("on") or self.journeys.get(True)
        allow = on_section["workflow_call"]["inputs"]["allow_blacksmith"]
        self.assertEqual(allow["type"], "boolean")
        self.assertIs(allow["required"], False)
        self.assertIs(allow["default"], False)

        worker = self.journeys["jobs"]["worker"]
        self.assertEqual(worker["permissions"], {"contents": "read"})
        self.assertEqual(worker["runs-on"], EXPECTED_RUNS_ON)
        self.assertEqual(worker["env"]["RUNNER_LABEL"], EXPECTED_RUNS_ON)
        self.assertEqual(worker["env"]["JOURNEY_ENVIRONMENT"], EXPECTED_ENV)

        collect = next(s for s in worker["steps"] if s.get("id") == "collect")
        self.assertEqual(collect["env"]["RUNNER_LABEL"], EXPECTED_RUNS_ON)
        self.assertEqual(collect["env"]["JOURNEY_ENVIRONMENT"], EXPECTED_ENV)

    def test_fallback_reason_written_to_step_summary(self) -> None:
        steps = self.journeys["jobs"]["worker"]["steps"]
        fallback = next(
            (s for s in steps if s.get("name") == "Note runner fallback in summary"),
            None,
        )
        self.assertIsNotNone(fallback)
        self.assertEqual(
            fallback["if"],
            "${{ vars.SKILLS_JOURNEY_RUNNER == 'blacksmith' && !inputs.allow_blacksmith }}",
        )
        self.assertIn('>> "$GITHUB_STEP_SUMMARY"', fallback["run"])
        self.assertIn("::notice title=Skills journey runner fallback::", fallback["run"])

    def test_runner_truth_table(self) -> None:
        for event_name in ("merge_group", "pull_request", "push", "schedule"):
            for runner_var in ("", "hosted", "blacksmith", "Blacksmith"):
                for forks in ("", "true", "false"):
                    allow = _eval_allow_blacksmith(event_name, forks)
                    label, env = _eval_runner(runner_var, allow)
                    want_paid = runner_var.lower() == "blacksmith" and (
                        event_name != "merge_group" or forks == "false"
                    )
                    self.assertEqual(
                        (label, env),
                        (
                            ("blacksmith-8vcpu-ubuntu-2404", "blacksmith")
                            if want_paid
                            else ("ubuntu-24.04", "github")
                        ),
                    )


if __name__ == "__main__":
    unittest.main(verbosity=2)
