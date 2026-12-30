"""The ClickHouse -> TrajectDB crossing (deploy/update/crossing.py) stays with the operator."""
from __future__ import annotations

import json
from pathlib import Path
import sqlite3
import subprocess
import sys
import unittest
from unittest import mock

ROOT = Path(__file__).resolve().parents[2]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from deploy.tests.test_update_plan import PREVIOUS, TARGET, FakeInstallation, PlanTestCase  # noqa: E402
from deploy.update import crossing  # noqa: E402
from deploy.update.contracts import ReasonCode  # noqa: E402
from deploy.update.install import CommandResult, InstallError  # noqa: E402
from deploy.update.orchestrator import ManualByDesign, refuse_crossing  # noqa: E402
from deploy.update.plan import BLOCKED, UPDATE_AVAILABLE, plan_json, plan_text  # noqa: E402
from deploy.update.trust import Verification  # noqa: E402

STOPPED = "no containers of Compose project exist: start it with `docker compose up -d`"


class CrossingTests(PlanTestCase):
    def install(self, *stores, volumes=(), app=True, **kwargs) -> FakeInstallation:
        """This release's checkout on a host that runs `app` and the given store containers."""
        installation = FakeInstallation(
            self.root,
            services={"app": f"futureagi/standalone:{PREVIOUS}", "postgres": "postgres:16",
                      "trajectdb": "ghcr.io/future-agi/trajectdb:v1.14.2",
                      "trajectdb-pg-mirror": "ghcr.io/future-agi/trajectdb:v1.14.2",
                      "code-executor": f"futureagi/code-executor:{PREVIOUS}"},
            env={"FUTURE_AGI_VERSION": PREVIOUS, "CODE_EXECUTOR_VERSION": PREVIOUS,
                 "SECRET_KEY": "not-a-real-secret-value"}, **kwargs)
        if app:
            installation.run("app", PREVIOUS)
            installation.run("code-executor", PREVIOUS)
            installation.run("postgres", "16.4")
        for store in stores:
            installation.run(store, "")
        installation.volumes = volumes
        return installation

    def assertCrossing(self, installation):
        plan = self.plan(installation)
        self.assertEqual(plan["decision"], BLOCKED)
        self.assertEqual(plan["manual_by_design"], "trajectdb_crossing")
        self.assertEqual(plan["reasons"][0], crossing.REFUSAL)
        self.assertIsNone(plan["next_command"])
        # check_stack's advice for a stopped stack is to start it: with this checkout, an empty TrajectDB.
        self.assertIsNone(installation.checked_containers)
        for text in (plan_text(plan), plan_json(plan)):
            self.assertIn("futureagi-migrate-to-trajectdb preflight", text)
            self.assertIn("docs/MIGRATION_TRAJECTDB.md", text)
            self.assertNotIn("up -d", text)
        with self.assertRaises(ManualByDesign) as caught:
            refuse_crossing(installation)
        self.assertEqual(caught.exception.reason_code, ReasonCode.UNSUPPORTED_INSTALLATION)
        self.assertEqual(caught.exception.crossing, "trajectdb_crossing")

    def assertCrossed(self, installation):
        plan = self.plan(installation)
        self.assertIsNone(plan["manual_by_design"])
        self.assertNotIn(crossing.REFUSAL, plan["reasons"])
        self.assertIsNotNone(installation.checked_containers)
        refuse_crossing(installation)
        return plan

    def test_a_clickhouse_install_is_refused_whatever_state_its_store_is_in(self):
        for status in ("running", "exited", "created", "paused"):
            with self.subTest(status=status):
                installation = self.install()
                installation.run("clickhouse", "", status=status)
                self.assertCrossing(installation)

    def test_the_crossing_comes_first_and_hides_no_other_reason(self):
        installation = self.install("clickhouse")
        plan = self.plan(installation, verification=Verification(False, error="no trusted signature"))
        self.assertEqual(plan["reasons"][0], crossing.REFUSAL)
        self.assertIn("the release signature is not verified: no trusted signature", plan["reasons"])

    def test_an_install_part_way_through_the_guide_is_still_refused(self):
        # The guide runs TrajectDB beside ClickHouse until the cutover.
        self.assertCrossing(self.install("clickhouse", "trajectdb", volumes=("clickhouse-data", "trajectdb-data")))

    def test_a_stopped_clickhouse_install_is_known_by_its_volume(self):
        # After `docker compose down` no container is left. The ordinary advice would start the new stack.
        self.assertCrossing(self.install(app=False, volumes=("clickhouse-data",), stack_reasons=[STOPPED]))
        self.assertCrossing(self.install(volumes=("clickhouse-data",)))  # the store container alone was removed

    def test_a_crossed_install_updates_with_the_legacy_volume_still_kept(self):
        plan = self.assertCrossed(self.install("trajectdb", volumes=("clickhouse-data", "trajectdb-data")))
        self.assertEqual(plan["decision"], UPDATE_AVAILABLE, plan["reasons"])
        self.assertEqual(plan["env_changes"]["FUTURE_AGI_VERSION"], TARGET)

    def test_a_stopped_crossed_install_and_a_host_without_either_store_get_the_ordinary_answer(self):
        for volumes in (("clickhouse-data", "trajectdb-data"), ("trajectdb-data",), ()):
            with self.subTest(volumes=volumes):
                plan = self.assertCrossed(self.install(app=False, volumes=volumes, stack_reasons=[STOPPED]))
                self.assertIn(STOPPED, plan["reasons"])

    def test_a_one_off_container_says_nothing_about_the_stack(self):
        installation = self.install("trajectdb")
        installation.run("clickhouse", "", oneoff=True)
        self.assertCrossed(installation)

    def test_a_cutover_receipt_alone_never_opens_the_crossing(self):
        # futureagi-migrate-to-trajectdb records that a phase ran, also when it copied nothing.
        state = self.root / "migration-state"
        state.mkdir()
        journal = sqlite3.connect(state / "migration_state.sqlite")
        self.addCleanup(journal.close)
        journal.execute("CREATE TABLE receipts(name TEXT PRIMARY KEY, payload TEXT, created_at TEXT)")
        journal.execute("INSERT INTO receipts VALUES('cutover', ?, '2026-12-30')",
                        (json.dumps({"phase": "cutover", "dry_run": False}),))
        journal.commit()
        self.assertCrossing(self.install("clickhouse"))

    def test_unreadable_volumes_are_an_error_and_never_no_clickhouse(self):
        installation = self.install()
        failed = CommandResult(["docker", "volume", "ls"], 1, "", "Cannot connect to the Docker daemon")
        installation.describe_failure = lambda result: "docker volume ls failed"
        with mock.patch.object(installation, "docker_run", return_value=failed), \
                self.assertRaisesRegex(InstallError, "docker volume ls failed"):
            crossing.crossing_refusal(installation, installation.containers())

    def test_the_refusal_names_a_guide_that_exists_and_holds_no_host_detail(self):
        guide = (ROOT / crossing.GUIDE).read_text(encoding="utf-8")
        self.assertIn(f"{crossing.TOOL} preflight", guide)
        self.assertIn("cutover", guide)
        self.assertNotIn(str(self.root), crossing.REFUSAL)
        self.assertNotRegex(crossing.REFUSAL, r"/Users/|/home/|\$\{")

    def test_the_tool_the_refusal_names_is_the_one_this_repository_ships(self):
        project = (ROOT / "deploy/migration/futureagi_migrate/pyproject.toml").read_text(encoding="utf-8")
        self.assertIn(f'{crossing.TOOL} = "futureagi_migrate.cli:main"', project)
        shown = subprocess.run([sys.executable, "-B", "-m", "futureagi_migrate", "--help"],
                               cwd=ROOT / "deploy/migration", capture_output=True, text=True, timeout=60)
        self.assertEqual(shown.returncode, 0, shown.stderr)
        self.assertIn("preflight", shown.stdout)

    def test_crosses_needs_the_old_store_on_one_side_and_the_new_one_on_the_other(self):
        old, new = {"app", "postgres", "clickhouse"}, {"app", "postgres", "trajectdb", "trajectdb-pg-mirror"}
        self.assertTrue(crossing.crosses(old, new))
        self.assertTrue(crossing.crosses(old | new, new))
        for source, target in ((new, new), (old, old), (new, old), (set(), new)):
            self.assertFalse(crossing.crosses(source, target))


if __name__ == "__main__":
    unittest.main()
