"""Temporal upgrade runbook stays present and aligned with the locked temporalio pin."""

from __future__ import annotations

import re
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
REQUIREMENTS = ROOT / "futureagi" / "requirements.txt"
REQUIREMENTS_TEST = ROOT / "futureagi" / "requirements-test.txt"
UV_LOCK = ROOT / "futureagi" / "uv.lock"
RUNBOOK = ROOT / "docs" / "ops" / "temporal-upgrade-runbook.md"
HELM_UPGRADING = ROOT / "deploy" / "helm" / "futureagi" / "UPGRADING.md"
DEPLOY_README = ROOT / "deploy" / "README.md"
COMPOSE_TEST = ROOT / "deploy" / "tests" / "test_temporal_compose_images.py"

REQ_PIN_RE = re.compile(r"^temporalio==([0-9]+\.[0-9]+\.[0-9]+)\s*$", re.MULTILINE)
UV_LOCK_PIN_RE = re.compile(
    r'name = "temporalio"\nversion = "([0-9]+\.[0-9]+\.[0-9]+)"'
)
MINIMUM_SERVER_RE = re.compile(r"MINIMUM\s*=\s*\((\d+),\s*(\d+),\s*(\d+)\)")


def locked_temporalio_version() -> str:
    req_match = REQ_PIN_RE.search(REQUIREMENTS.read_text(encoding="utf-8"))
    if req_match is None:
        raise AssertionError("futureagi/requirements.txt has no temporalio== pin")
    return req_match.group(1)


def minimum_server_version() -> str:
    match = MINIMUM_SERVER_RE.search(COMPOSE_TEST.read_text(encoding="utf-8"))
    if match is None:
        raise AssertionError("test_temporal_compose_images.py has no MINIMUM tuple")
    return ".".join(match.groups())


class TemporalUpgradeRunbookTest(unittest.TestCase):
    def test_temporalio_pin_matches_across_lockfiles(self) -> None:
        version = locked_temporalio_version()
        test_match = REQ_PIN_RE.search(REQUIREMENTS_TEST.read_text(encoding="utf-8"))
        lock_match = UV_LOCK_PIN_RE.search(UV_LOCK.read_text(encoding="utf-8"))
        self.assertIsNotNone(test_match)
        self.assertIsNotNone(lock_match)
        self.assertEqual(test_match.group(1), version)
        self.assertEqual(lock_match.group(1), version)

    def test_runbook_exists_and_names_temporalio_pin_and_steps(self) -> None:
        self.assertTrue(RUNBOOK.is_file(), f"Missing Temporal runbook: {RUNBOOK}")
        text = RUNBOOK.read_text(encoding="utf-8")
        pin = f"temporalio=={locked_temporalio_version()}"
        server_min = minimum_server_version()
        self.assertIn(pin, text)
        self.assertIn("temporalio/auto-setup", text)
        self.assertIn(server_min, text)
        self.assertIn("temporalio/temporal:1.9.1", text)
        self.assertIn("futureagi/tfc/temporal/tests/replay", text)
        self.assertIn("register_temporal_schedules", text)
        self.assertIn("workflow.patched", text)

    def test_helm_upgrading_links_temporal_runbook_and_names_pin(self) -> None:
        text = HELM_UPGRADING.read_text(encoding="utf-8")
        pin = f"temporalio=={locked_temporalio_version()}"
        self.assertIn(pin, text)
        self.assertIn("../../../docs/ops/temporal-upgrade-runbook.md", text)

    def test_deploy_readme_links_temporal_runbook_and_names_pin(self) -> None:
        text = DEPLOY_README.read_text(encoding="utf-8")
        pin = f"temporalio=={locked_temporalio_version()}"
        self.assertIn(pin, text)
        self.assertIn("../docs/ops/temporal-upgrade-runbook.md", text)


if __name__ == "__main__":
    unittest.main()
