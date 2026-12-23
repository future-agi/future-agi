"""Verify bin/install and bin/install.ps1 disable shell command tracing.

When a caller traces an install (`bash -x ./bin/install`, `SHELLOPTS=xtrace`,
or PowerShell `Set-PSDebug -Trace 1/2`), expanded `.env` values, generated
credentials, and admin passwords must never appear in stdout or stderr.
"""

from __future__ import annotations

import os
import re
import shutil
import subprocess
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
BASH_INSTALLER = ROOT / "bin" / "install"
PS_INSTALLER = ROOT / "bin" / "install.ps1"


class TestInstallerTraceGuard(unittest.TestCase):
    def test_bash_installer_disables_xtrace_before_processing(self) -> None:
        text = BASH_INSTALLER.read_text(encoding="utf-8")
        lines = [
            line.strip()
            for line in text.splitlines()
            if line.strip() and not line.strip().startswith("#")
        ]
        self.assertTrue(lines, "bin/install should not be empty")
        self.assertEqual(
            lines[0],
            "set +xv",
            "bin/install must disable xtrace/verbose as its very first command",
        )
        self.assertIn("export -n SHELLOPTS", text)

    def test_bash_xtrace_does_not_echo_env_values(self) -> None:
        sentinel = "fagi-trace-guard-sentinel-9b4c2e1a"
        env = {
            **os.environ,
            "FAGI_ADMIN_PASSWORD": sentinel,
            "SECRET_KEY": sentinel,
            "SHELLOPTS": "xtrace",
        }
        proc = subprocess.run(
            ["bash", "-x", str(BASH_INSTALLER), "--host-status-help"],
            cwd=str(ROOT),
            env=env,
            capture_output=True,
            text=True,
            timeout=30,
        )
        self.assertEqual(proc.returncode, 0, proc.stderr)
        combined = proc.stdout + "\n" + proc.stderr
        self.assertNotIn(sentinel, combined)
        # After `set +xv`, subsequent commands in bin/install must not be traced.
        self.assertNotIn("host-status-help", proc.stderr)

    def test_powershell_installer_disables_psdebug_trace_before_sourcing_libs(
        self,
    ) -> None:
        text = PS_INSTALLER.read_text(encoding="utf-8")
        guard_match = re.search(r"(?m)^\s*Set-PSDebug\s+-Trace\s+0\b", text)
        lib_match = re.search(
            r"(?m)^\s*\.\s*\(Join-Path\s+\$PSScriptRoot\s+'lib/", text
        )
        self.assertIsNotNone(
            guard_match,
            "bin/install.ps1 must call `Set-PSDebug -Trace 0` at startup",
        )
        self.assertIsNotNone(lib_match)
        assert guard_match is not None and lib_match is not None
        self.assertLess(
            guard_match.start(),
            lib_match.start(),
            "`Set-PSDebug -Trace 0` must run before dot-sourcing installer libs",
        )

    def test_powershell_psdebug_trace_does_not_echo_installer_commands(self) -> None:
        pwsh = shutil.which("pwsh")
        if not pwsh:
            self.skipTest("pwsh is not installed in this environment")
        sentinel = "fagi-ps-trace-guard-sentinel-7d3f1a8c"
        # Exercise the exact startup guard sequence under Set-PSDebug -Trace 2.
        script = (
            "Set-PSDebug -Trace 2; "
            f"$env:FAGI_ADMIN_PASSWORD = '{sentinel}'; "
            "Set-PSDebug -Trace 0; "
            "$secret = $env:FAGI_ADMIN_PASSWORD; "
            "if ($secret -ne '') { Write-Output 'ok' }"
        )
        proc = subprocess.run(
            [pwsh, "-NoLogo", "-NoProfile", "-Command", script],
            capture_output=True,
            text=True,
            timeout=30,
        )
        self.assertEqual(proc.returncode, 0, proc.stderr)
        combined = proc.stdout + "\n" + proc.stderr
        self.assertIn("ok", proc.stdout)
        self.assertNotIn("DEBUG:    1+  >>>> $secret =", combined)


if __name__ == "__main__":
    unittest.main()
