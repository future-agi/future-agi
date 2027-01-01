"""Tests for bin/install SQL Workbench ClickHouse principal provisioning."""

from __future__ import annotations

import json
import os
import re
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
INSTALL_SCRIPT = ROOT / "bin" / "install"


def _extract_sql_workbench_block() -> str:
    text = INSTALL_SCRIPT.read_text(encoding="utf-8")
    start_marker = (
        "# ---------------- provision SQL Workbench principal ----------------"
    )
    end_marker = (
        "# ---------------- telemetry in this project's containers ----------------"
    )
    start = text.index(start_marker)
    end = text.index(end_marker)
    return text[start:end]


FAKE_DOCKER = """\
import json, os, sys

state_path = os.environ["FAKE_STATE"]
with open(state_path, "r", encoding="utf-8") as fh:
    state = json.load(fh)

args = sys.argv[1:]
state["calls"].append(args)

if args[:2] == ["network", "inspect"]:
    print("172.20.0.0/16")
elif args[:2] == ["compose", "exec"]:
    # Record any env flags without leaking secrets into stdout.
    if "provision_sql_service" in args:
        # Simulate app logs on BOTH stdout and stderr around the DDL.
        sys.stderr.write("INFO booting Django settings\\n")
        sys.stdout.write("2026-12-22 INFO structlog startup line\\n")
        sys.stdout.write("WARNING ambient startup notice\\n")
        sys.stdout.write(
            "-- Application service principal only. Never distribute to notebooks or BI clients.\\n"
            "CREATE USER futureagi_sql_service IDENTIFIED WITH sha256_hash BY 'deadbeef' SALT 'cafebabe' HOST IP '172.20.0.0/16' SETTINGS readonly = 1;\\n"
            "GRANT SELECT ON default.spans TO futureagi_sql_service;\\n"
        )
        sys.stdout.write("2026-12-22 INFO shutdown telemetry flush\\n")
    elif "clickhouse-client" in args:
        if "--password" in args:
            state["password_in_argv"] = True
        if "--multiquery" in args:
            sql_in = sys.stdin.read()
            state["applied_sql"] = sql_in
            if "INFO" in sql_in or "WARNING" in sql_in:
                sys.stderr.write("Code: 62. DB::Exception: Syntax error: failed at position 1\\n")
                with open(state_path, "w", encoding="utf-8") as fh:
                    json.dump(state, fh)
                sys.exit(62)
            if state.get("actually_create", True):
                state["user_exists"] = True
        elif "--query" in args:
            print("1" if state.get("user_exists") else "0")
    else:
        sys.exit(2)
else:
    sys.exit(2)

with open(state_path, "w", encoding="utf-8") as fh:
    json.dump(state, fh)
"""


class SqlWorkbenchProvisioningTests(unittest.TestCase):
    def setUp(self) -> None:
        tmp = tempfile.TemporaryDirectory(prefix="sql-wb-install-")
        self.addCleanup(tmp.cleanup)
        self.base = Path(tmp.name)
        self.repo = self.base / "repo"
        self.repo.mkdir()
        self.shims = self.base / "shims"
        self.shims.mkdir()
        docker = self.shims / "docker"
        docker.write_text(f"#!{sys.executable} -I\n{FAKE_DOCKER}", encoding="utf-8")
        docker.chmod(0o700)
        self.state_path = self.base / "state.json"

    def _run_block(
        self,
        *,
        user_exists: bool = False,
        actually_create: bool = True,
        ch_password: str = "super-secret-clickhouse-admin-password",
    ):
        (self.repo / ".env").write_text(
            "SQL_WORKBENCH_CH_USER=futureagi_sql_service\n"
            "SQL_WORKBENCH_CH_PASSWORD=super-secret-workbench-password-123456\n"
            f"CH_PASSWORD={ch_password}\n",
            encoding="utf-8",
        )
        self.state_path.write_text(
            json.dumps(
                {
                    "user_exists": user_exists,
                    "actually_create": actually_create,
                    "calls": [],
                    "applied_sql": "",
                    "password_in_argv": False,
                }
            ),
            encoding="utf-8",
        )
        block = _extract_sql_workbench_block()
        script = (
            "set -eEuo pipefail\n"
            "on_err() { echo ERR-TRAP >&2; exit 9; }\n"
            "trap 'on_err $LINENO' ERR\n"
            'cd "$1"\n'
            'source "$2/bin/lib/env.sh"\n'
            'step() { printf "STEP %s\\n" "$*"; }\n'
            'ok() { printf "OK %s\\n" "$*"; }\n'
            'warn() { printf "WARN %s\\n" "$*"; }\n'
            'DC="docker compose"\n'
            'APP_SVC="app"\n'
            'APP_EXEC_USER="--user 10001"\n'
            'project_name="futureagi"\n'
            f"{block}\n"
        )
        env = {
            "PATH": f"{self.shims}{os.pathsep}{os.environ.get('PATH', '/usr/bin:/bin')}",
            "LC_ALL": "C",
            "FAKE_STATE": str(self.state_path),
        }
        result = subprocess.run(
            ["/bin/bash", "-c", script, "-", str(self.repo), str(ROOT)],
            env=env,
            capture_output=True,
            text=True,
            timeout=30,
        )
        state = json.loads(self.state_path.read_text(encoding="utf-8"))
        return result, state

    def test_strips_stdout_and_stderr_logs_verifies_user_and_hides_password_from_argv(
        self,
    ) -> None:
        result, state = self._run_block(user_exists=False, actually_create=True)
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn(
            "OK Provisioned ClickHouse SQL Workbench principal (futureagi_sql_service)",
            result.stdout,
        )
        self.assertNotIn("WARN", result.stdout)
        self.assertFalse(state["password_in_argv"])
        self.assertNotIn("super-secret-workbench-password-123456", result.stdout)
        self.assertNotIn("super-secret-clickhouse-admin-password", result.stdout)
        applied = state["applied_sql"]
        self.assertIn("CREATE USER futureagi_sql_service", applied)
        self.assertIn(
            "GRANT SELECT ON default.spans TO futureagi_sql_service;", applied
        )
        self.assertNotIn("INFO", applied)
        self.assertNotIn("WARNING", applied)

    def test_warns_if_clickhouse_returns_zero_without_creating_user(self) -> None:
        result, state = self._run_block(user_exists=False, actually_create=False)
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertNotIn(
            "OK Provisioned ClickHouse SQL Workbench principal", result.stdout
        )
        self.assertIn("was not found in system.users", result.stdout)
        self.assertFalse(state["password_in_argv"])

    def test_provisions_when_clickhouse_has_no_password(self) -> None:
        # Installs made before the installer generated CH_PASSWORD keep it empty.
        result, state = self._run_block(ch_password="")
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn(
            "OK Provisioned ClickHouse SQL Workbench principal (futureagi_sql_service)",
            result.stdout,
        )
        self.assertNotIn("WARN", result.stdout)
        clients = [call for call in state["calls"] if "clickhouse-client" in call]
        self.assertEqual(len(clients), 3)
        for call in clients:
            self.assertEqual(
                call[:5], ["compose", "exec", "-T", "clickhouse", "clickhouse-client"]
            )

    def test_the_password_arguments_expand_when_empty_on_bash_3(self) -> None:
        # bash before 4.4 (macOS has 3.2) fails on "${a[@]}" of an empty array
        # under `set -u`. Newer ones accept it, so running the block on them
        # cannot show it: check how the script writes the expansion.
        block = _extract_sql_workbench_block()
        self.assertIn('${ch_env_args[@]+"${ch_env_args[@]}"}', block)
        self.assertEqual(re.findall(r'(?<!\+)"\$\{ch_env_args\[@\]\}"', block), [])


if __name__ == "__main__":
    unittest.main()
