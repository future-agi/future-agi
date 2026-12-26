"""Standalone bootstrap operator-mode scoping, bounded retry, and install fail-fast tests.

Discovered automatically by `standalone-ci.yml`'s `test_standalone_*.py` glob.
"""

from __future__ import annotations

import configparser
import os
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

TESTS_DIR = Path(__file__).resolve().parent
if str(TESTS_DIR) not in sys.path:
    sys.path.insert(0, str(TESTS_DIR))

from test_install_bootstrap_fail_fast import (  # noqa: E402, F401
    InstallBootstrapFailFastTests,
)

ROOT = Path(__file__).resolve().parents[2]
COMPOSE = ROOT / "docker-compose.yml"
SUPERVISORD = ROOT / "deploy" / "standalone" / "supervisord.conf"
RUN_BOOTSTRAP = ROOT / "deploy" / "standalone" / "bin" / "run-bootstrap"


class StandaloneBootstrapOperatorModeTests(unittest.TestCase):
    def test_app_service_does_not_set_startup_db_mutation_mode_service_wide(self) -> None:
        text = COMPOSE.read_text(encoding="utf-8")
        self.assertNotIn("STARTUP_DB_MUTATION_MODE", text)

    def test_only_supervisor_bootstrap_program_sets_operator_mode(self) -> None:
        parser = configparser.RawConfigParser()
        parser.read(SUPERVISORD, encoding="utf-8")
        programs = {
            section.split(":", 1)[1]: dict(parser.items(section))
            for section in parser.sections()
            if section.startswith("program:")
        }
        self.assertEqual(
            programs["bootstrap"]["command"], "/opt/futureagi/bin/run-bootstrap"
        )
        self.assertIn(
            'STARTUP_DB_MUTATION_MODE="operator"',
            programs["bootstrap"].get("environment", ""),
        )
        for name, cfg in programs.items():
            if name == "bootstrap":
                continue
            self.assertNotIn(
                "STARTUP_DB_MUTATION_MODE",
                cfg.get("environment", ""),
                f"program:{name} must not set STARTUP_DB_MUTATION_MODE",
            )

    def test_run_bootstrap_sets_operator_mode_and_bounds_retries(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            stub = root / "stub_bootstrap.py"
            seen_file = root / "seen_mode.txt"
            seen_phase_file = root / "seen_phase.txt"
            attempt_file = root / "attempts"
            status_file = root / "status.json"

            # 1) Default sets operator mode + full (all) upgrade reconcile phase and clears attempts.
            stub.write_text(
                "import os, pathlib, sys\n"
                f"pathlib.Path({str(seen_file)!r}).write_text(os.environ.get('STARTUP_DB_MUTATION_MODE', ''))\n"
                f"pathlib.Path({str(seen_phase_file)!r}).write_text(os.environ.get('FI_UPGRADE_RECONCILE_PHASE', ''))\n"
                "sys.exit(int(os.environ.get('STUB_RC', '0')))\n",
                encoding="utf-8",
            )
            env = {
                k: v
                for k, v in os.environ.items()
                if k in ("PATH", "HOME", "TMPDIR", "LANG")
            }
            env.update(
                {
                    "FI_BOOTSTRAP_PYTHON": sys.executable,
                    "FI_BOOTSTRAP_SCRIPT": str(stub),
                    "FI_BOOTSTRAP_ATTEMPT_FILE": str(attempt_file),
                    "FI_BOOTSTRAP_STATUS_FILE": str(status_file),
                    "FI_BOOTSTRAP_MAX_RETRIES": "3",
                }
            )
            ok = subprocess.run(
                ["bash", str(RUN_BOOTSTRAP)],
                env=env,
                capture_output=True,
                text=True,
                check=False,
            )
            self.assertEqual(ok.returncode, 0, ok.stderr)
            self.assertEqual(seen_file.read_text(encoding="utf-8"), "operator")
            self.assertEqual(seen_phase_file.read_text(encoding="utf-8"), "all")
            self.assertFalse(attempt_file.exists())

            # 2) Explicit overrides are preserved.
            env_override = {
                **env,
                "STARTUP_DB_MUTATION_MODE": "disabled",
                "FI_UPGRADE_RECONCILE_PHASE": "expand",
            }
            ok2 = subprocess.run(
                ["bash", str(RUN_BOOTSTRAP)],
                env=env_override,
                capture_output=True,
                text=True,
                check=False,
            )
            self.assertEqual(ok2.returncode, 0, ok2.stderr)
            self.assertEqual(seen_file.read_text(encoding="utf-8"), "disabled")
            self.assertEqual(seen_phase_file.read_text(encoding="utf-8"), "expand")

            # 3) Consecutive failures stop at FI_BOOTSTRAP_MAX_RETRIES=3 with FAILED log.
            fail_env = {**env, "STUB_RC": "1"}
            r1 = subprocess.run(["bash", str(RUN_BOOTSTRAP)], env=fail_env, capture_output=True, text=True)
            r2 = subprocess.run(["bash", str(RUN_BOOTSTRAP)], env=fail_env, capture_output=True, text=True)
            r3 = subprocess.run(["bash", str(RUN_BOOTSTRAP)], env=fail_env, capture_output=True, text=True)
            self.assertEqual(r1.returncode, 1)
            self.assertEqual(r2.returncode, 1)
            # 3rd failure hits cap -> emits FAILED and exits 0 so supervisord stops retrying.
            self.assertEqual(r3.returncode, 0, r3.stderr)
            self.assertIn("[bootstrap] FAILED: bootstrap failed 3 consecutive times", r3.stderr)
            self.assertIn('"phase": "failed"', status_file.read_text(encoding="utf-8"))


if __name__ == "__main__":
    unittest.main()
